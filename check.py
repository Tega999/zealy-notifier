import asyncio
import html
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from playwright.async_api import async_playwright

TELEGRAM_API = "https://api.telegram.org"
STATE_FILE = "state.json"
REMINDER_MINUTES = 11
LOOP_SECONDS = 270
EVERY = 10


def slug_from_url(url):
    parts = urlparse(url).path.strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "cw":
        return parts[1]
    return url


def git_sync_pull():
    """Pull the latest committed state from origin before reading the local file,
    so an overlapping run doesn't work from a stale snapshot."""
    try:
        subprocess.run(
            ["git", "pull", "--rebase", "--autostash"],
            check=False, timeout=20,
            capture_output=True, text=True,
        )
    except Exception as e:
        print("git sync pull failed (continuing with local file):", e)


def git_commit_and_push():
    """Commit and push state.json immediately, retrying briefly on conflict."""
    try:
        subprocess.run(["git", "add", STATE_FILE], check=False, timeout=10)
        commit = subprocess.run(
            ["git", "commit", "-m", "update"],
            check=False, timeout=10, capture_output=True, text=True,
        )
        if "nothing to commit" in (commit.stdout + commit.stderr):
            return
        for attempt in range(3):
            pull = subprocess.run(
                ["git", "pull", "--rebase", "--autostash"],
                check=False, timeout=20, capture_output=True, text=True,
            )
            push = subprocess.run(
                ["git", "push"], check=False, timeout=20, capture_output=True, text=True,
            )
            if push.returncode == 0:
                return
            print(f"Push attempt {attempt + 1} failed, retrying:", push.stderr[-300:])
            time.sleep(2 + attempt * 2)
        print("Push failed after retries; next cycle will retry again.")
    except Exception as e:
        print("Commit/push failed:", e)


def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {"campaigns": {}}


def save_state(state):
    try:
        json.dump(state, open(STATE_FILE, "w"), ensure_ascii=False, indent=2)
    except Exception as e:
        print("Save failed:", e)


async def fetch_questboard(browser, url, slug, semaphore):
    expected = f"/communities/{slug}/questboard/v2"

    def is_questboard_response(response):
        return (
            expected in response.url
            and "api-v1.zealy.io" in response.url
            and response.status == 200
        )

    async with semaphore:
        page = await browser.new_page()
        try:
            async with page.expect_response(is_questboard_response, timeout=30000) as response_info:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                if resp is None or resp.status >= 400:
                    raise RuntimeError(f"Page returned HTTP {resp.status if resp else 'no response'}")
            api_response = await response_info.value
            categories = await api_response.json()
            if not isinstance(categories, list):
                raise RuntimeError("Unexpected questboard response shape")
            return categories
        finally:
            await page.close()


async def fetch_all(browser, urls_and_slugs, semaphore):
    return await asyncio.gather(
        *(fetch_questboard(browser, url, slug, semaphore) for url, slug in urls_and_slugs),
        return_exceptions=True,
    )


def flatten_quests(categories):
    quests = {}
    for cat in categories:
        cat_id = cat.get("id")
        cat_title = cat.get("title", "Uncategorized")
        for q in cat.get("quests", []):
            qid = q.get("id")
            if not qid or not cat_id:
                continue
            quests[qid] = {
                "id": qid,
                "name": q.get("name", "Untitled quest"),
                "category_id": cat_id,
                "category_title": cat_title,
                "locked": bool(q.get("locked", False)),
                "conditions": q.get("conditions") or [],
                "condition_operator": str(q.get("conditionOperator", "AND")).upper(),
                "rewards": q.get("rewards") or [],
            }
    return quests


def parse_datetime(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def timer_unlock_at(quest, now):
    conditions = quest["conditions"]
    date_conditions = [c for c in conditions if c.get("type") == "date" and not c.get("fulfilled", False)]
    if not date_conditions:
        return None
    future = [d for c in date_conditions if (d := parse_datetime(c.get("value"))) and d > now]
    if not future:
        return None
    non_date = [c for c in conditions if c.get("type") != "date"]
    op = quest["condition_operator"]
    if op == "AND":
        if any(not c.get("fulfilled", False) for c in non_date):
            return None
        return max(future)
    if op == "OR":
        return min(future)
    return None


def reward_label(quest):
    vals = [f'{r.get("value", 0)} XP' for r in quest.get("rewards", []) if r.get("type") == "xp"]
    return ", ".join(vals)


def quest_link(slug, quest):
    return f"https://zealy.io/cw/{slug}/questboard/{quest['category_id']}/{quest['id']}"


def telegram_send(token, chat_id, text):
    r = requests.post(
        f"{TELEGRAM_API}/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
        timeout=30,
    )
    r.raise_for_status()
    payload = r.json()
    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "unknown telegram error"))


def try_send(token, chat_id, text, errors, context):
    try:
        telegram_send(token, chat_id, text)
        return True
    except Exception as e:
        errors.append(f"{context}: {e}")
        print(f"ERROR sending ({context}): {e}")
        return False


def build_message(kind, project, quest, unlock_at=None):
    name = html.escape(quest["name"])
    category = html.escape(quest["category_title"])
    reward = reward_label(quest)
    reward_line = f"\n<b>Reward:</b> {html.escape(reward)}" if reward else ""
    link = html.escape(quest_link(project["slug"], quest), quote=True)
    community = html.escape(project["name"])

    if kind == "new":
        heading = f"🆕 <b>{community} | New quest</b>"
        extra = ""
    elif kind == "reminder":
        heading = "⏰ <b>Quest unlock reminder</b>"
        extra = f"\n<b>Community:</b> {community}\n<b>Unlocks in ~{REMINDER_MINUTES} minutes</b>"
    else:
        heading = "🔓 <b>Quest is now available</b>"
        extra = f"\n<b>Community:</b> {community}"

    return f"{heading}{extra}\n<b>Quest:</b> {name}\n<b>Category:</b> {category}{reward_line}\n<a href=\"{link}\">Open exact quest</a>"


def process_project(project, current_quests, project_state, token, chat_id, now, errors):
    was_initialized = project_state.get("initialized", False)
    old_quests = project_state.get("quests", {})
    next_quests = {}
    sent = 0

    for qid, quest in current_quests.items():
        previous = old_quests.get(qid)
        record = dict(previous or {})
        was_locked = previous.get("locked", quest["locked"]) if previous else quest["locked"]
        record.update({"name": quest["name"], "category_id": quest["category_id"], "locked": quest["locked"]})

        if previous is None:
            record.setdefault("new_notified", False)
            record.setdefault("timer_reminded", False)
            record.setdefault("unlock_notified", False)
            if was_initialized:
                if try_send(token, chat_id, build_message("new", project, quest), errors, f"{project['name']}/{quest['name']} new"):
                    record["new_notified"] = True
                    sent += 1
            else:
                record["new_notified"] = True

        unlock_at = timer_unlock_at(quest, now) if quest["locked"] else None
        if unlock_at and not record.get("timer_reminded", False) and now >= unlock_at - timedelta(minutes=REMINDER_MINUTES) and now < unlock_at:
            if try_send(token, chat_id, build_message("reminder", project, quest, unlock_at), errors, f"{project['name']}/{quest['name']} reminder"):
                record["timer_reminded"] = True
                sent += 1

        if previous and was_locked and not quest["locked"] and not record.get("unlock_notified", False):
            if record.get("timer_reminded", False):
                record["unlock_notified"] = True
            elif try_send(token, chat_id, build_message("unlocked", project, quest), errors, f"{project['name']}/{quest['name']} unlocked"):
                record["unlock_notified"] = True
                sent += 1

        next_quests[qid] = record

    project_state["initialized"] = True
    project_state["quests"] = next_quests
    return sent


async def run_cycle(browser, projects, bot_token, chat_id, semaphore):
    # Re-sync with the latest committed state right before each cycle.
    git_sync_pull()
    state = load_state()
    state.setdefault("campaigns", {})

    now = datetime.now(timezone.utc)
    total_sent = 0
    results = await fetch_all(browser, [(p["url"], p["slug"]) for p in projects], semaphore)

    for project, result in zip(projects, results):
        slug = project["slug"]
        try:
            if isinstance(result, Exception):
                raise result
            quests = flatten_quests(result)
            pstate = state["campaigns"].setdefault(slug, {})
            errors = []
            sent = process_project(project, quests, pstate, bot_token, chat_id, now, errors)
            total_sent += sent
            print(f"{slug}: {len(quests)} quests, {sent} notifications sent")
        except Exception as e:
            print(f"ERROR monitoring {slug}: {e}")

    save_state(state)
    # Commit + push immediately after this cycle, so the NEXT cycle (in this
    # run or an overlapping one) sees the update right away instead of
    # waiting until the whole workflow run ends.
    git_commit_and_push()
    return total_sent


async def main_async():
    bot_token = os.environ["BOT_TOKEN"]
    chat_id = os.environ["CHAT_ID"]
    urls = [u for u in os.environ["ZEALY_URL"].replace(",", "\n").splitlines() if u.strip().startswith("http")]

    projects = []
    seen_slugs = set()
    for u in urls:
        slug = slug_from_url(u.strip())
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)
        projects.append({"url": u.strip(), "slug": slug, "name": slug})

    # One-time prune of projects no longer in ZEALY_URL, synced first.
    git_sync_pull()
    state = load_state()
    state.setdefault("campaigns", {})
    for old_slug in list(state["campaigns"].keys()):
        if old_slug not in seen_slugs:
            del state["campaigns"][old_slug]
    save_state(state)
    git_commit_and_push()

    start = time.time()
    total_sent = 0

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        semaphore = asyncio.Semaphore(4)
        try:
            while True:
                t = time.time()
                sent = await run_cycle(browser, projects, bot_token, chat_id, semaphore)
                total_sent += sent
                if time.time() - start + EVERY > LOOP_SECONDS:
                    break
                elapsed = time.time() - t
                await asyncio.sleep(max(0, EVERY - elapsed))
        finally:
            await browser.close()

    print(f"Done. Total notifications sent: {total_sent}")


if __name__ == "__main__":
    asyncio.run(main_async())
