import os, re, json, time, requests
from playwright.sync_api import sync_playwright

urls = [u for u in re.split(r"[\s,]+", os.environ["ZEALY_URL"]) if u.startswith("http")]
f = "seen.txt"
try:
    data = {k: set(v) for k, v in json.load(open(f)).items()}
except Exception:
    data = {}

# Remove any project no longer in ZEALY_URL (keeps seen.txt matching your current list)
removed = [k for k in data.keys() if k not in urls]
for k in removed:
    del data[k]
if removed:
    print("Removed old projects no longer in ZEALY_URL:", removed)

LOOP_SECONDS = 270
EVERY = 15
start = time.time()

STATIC_JUNK = {
    "accept all", "only necessary", "your privacy",
    "see our cookie policy for more info.",
    "we and our partners save information on your device to offer a customized experience and enable visitor statistics. you decide which type of cookies you accept in addition to the necessary ones needed for the website to work. you may change your settings at any time by clicking on cookie preferences in the footer.",
    "home", "quests", "leaderboard", "information", "general",
    "discover communities", "create new community", "customize",
    "search among my communities", "connect to zealy",
    "join the community to start completing quests and claiming rewards.",
    "join the competition", "complete challenge", "daily challenge",
    "today progress", "earn up to", "sprint", "50 zaps", "locked",
}

JUNK_PATTERNS = [
    re.compile(r"^\d+\s*/\s*\d+$"),
    re.compile(r"^$"),
    re.compile(r"^day\s*\d+\s*[-–—]", re.IGNORECASE),
    re.compile(r"^unlocks?\s+in\s+\d+\s+(minute|hour|second|day)s?$", re.IGNORECASE),
]

AD_KEYWORDS = [
    "trade $", "win a share", "win daily prizes", "climb the volume",
    "climb the leaderboard", "deposit, play originals",
    "connect your gate account", "zaps", "2up", "gate account",
    "play originals & complete quests", "generate profits in bitcoin",
]

ERROR_SIGNS = [
    "something went wrong", "error", "not found", "oops",
    "try again", "unavailable", "maintenance", "please wait",
    "loading", "no quests available", "frozen", "exceeds the free plan",
    "quest claiming is frozen", "upgrades the plan",
]

def is_junk(line):
    low = line.strip().lower()
    if low in STATIC_JUNK:
        return True
    for pat in JUNK_PATTERNS:
        if pat.match(low):
            return True
    for kw in AD_KEYWORDS:
        if kw in low:
            return True
    return False

def looks_broken(raw_lines):
    if len(raw_lines) < 8:
        return True
    low_joined = " ".join(raw_lines).lower()
    hits = sum(1 for sign in ERROR_SIGNS if sign in low_joined)
    return hits >= 1

def send(text):
    try:
        requests.post(
            f"https://api.telegram.org/bot{os.environ['BOT_TOKEN']}/sendMessage",
            data={"chat_id": os.environ["CHAT_ID"], "text": text[:4000]},
            timeout=20)
    except Exception as e:
        print("Telegram failed:", e)

def save():
    try:
        json.dump({k: sorted(v) for k, v in data.items()}, open(f, "w"))
    except Exception as e:
        print("Save failed:", e)

def check(pg, url):
    try:
        pg.goto(url, timeout=45000)
        pg.wait_for_timeout(4000)
        for _ in range(3):
            pg.mouse.wheel(0, 2000)
            pg.wait_for_timeout(1000)
        raw_lines = [l.strip() for l in pg.inner_text("body").splitlines() if len(l.strip()) > 3]
    except Exception as e:
        print("Failed:", url, e)
        return

    if looks_broken(raw_lines):
        print("Page looks broken/frozen, skipping:", url)
        return

    lines = {l for l in raw_lines if not is_junk(l)}
    if not lines:
        print("Empty page (after filtering):", url)
        return

    old = data.get(url, set())
    new = lines - old
    if old and new:
        parts = url.split("/")
        name = parts[4] if len(parts) > 4 else url
        send(f"New on Zealy ({name}):\n" + "\n".join(sorted(new)[:15]) + f"\n\n{url}")
    data[url] = old | lines
    save()

try:
    with sync_playwright() as p:
        b = p.chromium.launch()
        ctx = b.new_context()
        # Open one tab per project, kept open and reused across cycles
        pages = {url: ctx.new_page() for url in urls}
        while True:
            t = time.time()
            for url in urls:
                check(pages[url], url)
            if time.time() - start + EVERY > LOOP_SECONDS:
                break
            time.sleep(max(0, EVERY - (time.time() - t)))
        b.close()
except Exception as e:
    print("Loop crashed:", e)
finally:
    save()
