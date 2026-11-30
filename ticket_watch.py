#!/usr/bin/env python3
"""
ticket_watch.py - alerts for LCD Soundsystem @ Belly Up Aspen (Dec 30 & 31, 2026)

Watches:
  1. Official Belly Up page(s)  -> alert when "sold out" disappears or the LCD section changes
  2. Resale prices              -> SeatGeek API (+ optional aggregator pages); alert on drops / under your max
  3. Forums / feeds             -> Reddit RSS + any RSS/Atom feed (e.g. Google Alerts) for ticket-selling posts

Alerts go to your phone via ntfy.sh (free, no account). Zero dependencies: Python 3.8+ only.

Setup:
  1. Install the ntfy app (iOS/Android), subscribe to a long random topic name.
  2. export NTFY_TOPIC="your-long-random-topic"
     export SEATGEEK_CLIENT_ID="..."   (free at https://seatgeek.com/build)
  3. python3 ticket_watch.py --test     (sends a test alert)
  4. Schedule it every 5-10 minutes (cron example at the bottom).
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from html import unescape
from pathlib import Path

# =============================== CONFIG ====================================
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "CHANGE-ME-to-a-long-random-string")
SEATGEEK_CLIENT_ID = os.getenv("SEATGEEK_CLIENT_ID", "")

TICKETS_NEEDED = 2                 # SeatGeek's lowest_price can be a single, so check pair availability
MAX_PRICE_PER_TICKET = 700         # <-- EDIT: alert when a price is at or below this
DROP_ALERT_PCT = 10                # also alert when price falls this % since the last check
WATCH_DATES = {"2026-12-30", "2026-12-31"}

# Official pages. Paste the exact LCD Soundsystem event pages from the Belly Up site
# (and the ticketing page it links to) here. The more specific the URL, the better.
OFFICIAL_URLS = [
    "https://tickets.bellyupaspen.com/link/event?event=lcd-soundsystem-12-31-26",
    "https://tickets.bellyupaspen.com/link/event?event=lcd-soundsystem-12-30-26",
    "https://tix.axs.com/qyNwCQAAAACnlx7cAAAAAABT%2fv%2f%2f%2fwD%2f%2f%2f%2f%2fA2F4cwD%2f%2f%2f%2f%2f%2f%2f%2f%2f%2fw%3d%3d/shop/marketplace?axssid=token_33e8db86ae62&locale=en-US&originalReferringURL=https%3A%2F%2Fwww.axs.com%2F%3F__cf_chl_tk%3DTd7_zKNbcOcY3At4GoB.uqLmifeD6RcVMZJTYVxrWbI-1796002860-1.0.1.1-D5YDnfa2TaxLCJHbQfD8MPxOdzc2z1FqX0LjX4uHHSk&axsEventId=1589160",
]
NOTIFY_ON_PAGE_CHANGE = True       # also alert on any change to the LCD section of those pages

# Resale pages to watch. Each entry: name, url, and optionally:
#   regex   - pattern whose first capture group is the price (default looks for "from $123")
#   divisor - set to 2 if the page shows a total for a pair instead of a per-ticket price
# Big marketplaces often block automated requests from cloud servers. If one does, the script
# alerts you once ("Source problem") and you should rely on that site's own app alerts instead.
# Run with --probe (or the "probe" option in GitHub Actions) to see what each page returns.
PRICE_PAGES = [
    {"name": "StubHub 12/30", "url": "https://www.stubhub.com/lcd-soundsystem-aspen-tickets-12-30-2026/event/161937868/",
     "regex": r"\$\s?([\d,]+)\s*incl\.? fees"},
    {"name": "StubHub 12/31", "url": "https://www.stubhub.com/lcd-soundsystem-aspen-tickets-12-31-2026/event/161936020/",
     "regex": r"\$\s?([\d,]+)\s*incl\.? fees"},
    {"name": "EventWorld 12/30", "url": "https://www.eventworld.com/lcd-soundsystem-aspen-tickets-12-30-2026/event/547632"},
    {"name": "EventWorld 12/31", "url": "https://www.eventworld.com/lcd-soundsystem-aspen-bilety-12-31-2026/event/547631"},
    {"name": "Vivid Seats 12/31", "url": "https://www.vividseats.com/lcd-soundsystem-tickets-aspen-belly-up-aspen-12-31-2026--concerts-rock/production/7479641"},
    {"name": "Cash or Trade 12/31", "url": "https://cashortrade.org/lcd-soundsystem-at-belly-up-aspen-tickets/event/68aa3c29-e3a1-42be-8b9b-5b7127844071"},
    {"name": "Cash or Trade 12/30", "url": "https://cashortrade.org/lcd-soundsystem-at-belly-up-aspen-tickets/event/7029b194-57b8-4094-a9ea-ef01d45b4243"},
    # Add more by pasting the exact event-page URL for each date, e.g.:
    # {"name": "Vivid Seats 12/30", "url": "https://www.vividseats.com/...."},
    # {"name": "Vivid Seats 12/31", "url": "https://www.vividseats.com/...."},
    # {"name": "Cash or Trade 12/30", "url": "https://www.cashortrade.org/...."},
    # {"name": "SeatPick", "url": "https://seatpick.com/lcd-soundsystem-tickets/aspen"},
]

# RSS/Atom feeds to scan for people selling tickets.
# Add Google Alerts feeds here (create alert -> "Deliver to: RSS feed" -> copy the feed URL).
FEEDS = [
    "https://www.reddit.com/search.rss?q=%22LCD+Soundsystem%22+Aspen&sort=new",
    "https://www.reddit.com/search.rss?q=%22LCD+Soundsystem%22+%22Belly+Up%22&sort=new",
    "https://www.reddit.com/r/lcdsoundsystem/new.rss",
    "https://www.reddit.com/r/Aspen/new.rss",
    "https://www.google.com/alerts/feeds/00621227001972169396/3793513192982385742",
    "https://www.google.com/alerts/feeds/00621227001972169396/7665372016533930343",
    "https://www.google.com/alerts/feeds/00621227001972169396/14885443022115661537",
]
# A post must match all three patterns to trigger an alert.
RE_ARTIST = re.compile(r"lcd", re.I)
RE_TICKET = re.compile(r"ticket|tix|selling|for sale|spare|extra|face value|\bWTS\b", re.I)
RE_SHOW = re.compile(r"aspen|belly ?up|12/3[01]|dec(ember)?\.? ?3[01]|\bnye\b|new year", re.I)
# ===========================================================================

STATE_FILE = Path(__file__).with_name("ticket_watch_state.json")
UA = "Mozilla/5.0 (compatible; ticket-watch/1.0; personal use)"


def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def visible_text(html):
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", unescape(html)).strip()


def notify(title, message, url=None, priority="default", tags=""):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] ALERT: {title} | {message} {url or ''}")
    if NTFY_TOPIC.startswith("CHANGE-ME"):
        print("  (NTFY_TOPIC not set - printed only)")
        return
    headers = {"Title": title.encode("ascii", "ignore").decode(), "Priority": priority}
    if url:
        headers["Click"] = url
    if tags:
        headers["Tags"] = tags
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{NTFY_TOPIC}", data=message.encode("utf-8"),
            headers=headers, method="POST")
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"  ntfy send failed: {e}")


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


# --------------------------- 1. official pages -----------------------------
SOLD_OUT = re.compile(r"sold[\s-]*out", re.I)


def lcd_section(text):
    """Only the text near 'LCD Soundsystem', so other shows changing doesn't trigger alerts."""
    chunks = [text[max(0, m.start() - 200): m.end() + 300]
              for m in re.finditer(r"LCD\s*Soundsystem", text, re.I)]
    return " | ".join(chunks) if chunks else text


def check_official(state, first_run):
    for url in OFFICIAL_URLS:
        key = "official:" + url
        section = lcd_section(visible_text(http_get(url)))
        cur = {"status": "sold_out" if SOLD_OUT.search(section) else "open",
               "hash": hashlib.sha1(section.encode()).hexdigest()}
        prev = state.get(key)
        if prev:
            if prev["status"] == "sold_out" and cur["status"] == "open":
                notify("OFFICIAL TICKETS MAY BE AVAILABLE",
                       f"'Sold out' no longer shown for LCD on {url}. Go check now! Need {TICKETS_NEEDED}.",
                       url, "urgent", "rotating_light,ticket")
            elif NOTIFY_ON_PAGE_CHANGE and prev["hash"] != cur["hash"]:
                notify("Belly Up page changed",
                       f"The LCD section changed on {url}. Could be a release, a new date, or just a layout tweak.",
                       url, "high", "eyes")
        state[key] = cur


# --------------------------- 2. resale prices ------------------------------
def handle_price(state, key, label, price, url):
    if price is None:
        return
    prev = state.get(key)
    reasons = []
    if price <= MAX_PRICE_PER_TICKET and (not prev or prev["last"] > MAX_PRICE_PER_TICKET):
        reasons.append(f"at/below your ${MAX_PRICE_PER_TICKET} max")
    if prev and prev["last"] > 0 and price <= prev["last"] * (1 - DROP_ALERT_PCT / 100):
        reasons.append(f"down {round((1 - price / prev['last']) * 100)}% from ${prev['last']:.0f}")
    if reasons:
        notify(f"Price drop: {label}",
               f"Lowest listing is now ${price:.0f}/ticket ({'; '.join(reasons)}). "
               f"Verify you can buy {TICKETS_NEEDED} together and check total with fees.",
               url, "high", "moneybag")
    state[key] = {"last": price}


def check_seatgeek(state, first_run):
    if not SEATGEEK_CLIENT_ID:
        print("SeatGeek skipped (no SEATGEEK_CLIENT_ID)")
        return
    q = urllib.parse.urlencode({"q": "LCD Soundsystem", "venue.city": "Aspen",
                                "per_page": 25, "client_id": SEATGEEK_CLIENT_ID})
    data = json.loads(http_get("https://api.seatgeek.com/2/events?" + q))
    for ev in data.get("events", []):
        date = (ev.get("datetime_local") or "")[:10]
        if date in WATCH_DATES:
            low = (ev.get("stats") or {}).get("lowest_price")
            handle_price(state, f"seatgeek:{date}", f"SeatGeek {date}", low, ev.get("url"))


PRICE_RE = re.compile(r"(?:from|starting from|starting at|costs|lowest price)\D{0,15}\$\s?([\d,]+)", re.I)
BLOCK_MARKERS = re.compile(r"captcha|access denied|are you a robot|pardon the interruption|unusual traffic|verify you are human", re.I)
FAILS_BEFORE_ALERT = 3


def fetch_text(url):
    """Returns (http_status, visible_text). Status 0 means a network error."""
    try:
        return 200, visible_text(http_get(url))
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def page_regex(p):
    return re.compile(p["regex"], re.I) if p.get("regex") else PRICE_RE


def check_price_pages(state, first_run):
    for p in PRICE_PAGES:
        key = "page:" + p["url"]
        status, text = fetch_text(p["url"])
        m = page_regex(p).search(text) if text else None
        problem = None
        if status != 200 or (BLOCK_MARKERS.search(text[:3000]) and not m):
            problem = f"blocked or unreachable (HTTP {status})"
        elif not m:
            problem = "no price found on the page (layout changed or it needs JavaScript)"
        fail_key = "fails:" + key
        if problem:
            state[fail_key] = state.get(fail_key, 0) + 1
            if state[fail_key] == FAILS_BEFORE_ALERT:
                notify(f"Source problem: {p['name']}",
                       f"{problem}. Check it manually or rely on that site's own alerts.",
                       p["url"], "low", "warning")
            continue
        state[fail_key] = 0
        price = float(m.group(1).replace(",", "")) / p.get("divisor", 1)
        handle_price(state, key, p["name"], price, p["url"])


def probe():
    """Shows what each source returns from this machine. Use it to see which sites work."""
    for p in PRICE_PAGES:
        status, text = fetch_text(p["url"])
        m = page_regex(p).search(text) if text else None
        print(f"{p['name']}: HTTP {status}, {len(text)} chars, "
              f"block-marker={bool(BLOCK_MARKERS.search(text[:3000]))}, price-match={m.group(0) if m else None}")
    for url in OFFICIAL_URLS:
        status, text = fetch_text(url)
        print(f"OFFICIAL {url}: HTTP {status}, {len(text)} chars, "
              f"mentions LCD={bool(re.search('LCD', text, re.I))}, sold-out text={bool(SOLD_OUT.search(lcd_section(text)))}")
    for url in FEEDS:
        try:
            print(f"FEED {url[:70]}: {len(parse_feed(http_get(url)))} items")
        except Exception as e:
            print(f"FEED {url[:70]}: failed ({e})")
        time.sleep(2)
    if SEATGEEK_CLIENT_ID:
        try:
            q = urllib.parse.urlencode({"q": "LCD Soundsystem", "venue.city": "Aspen", "client_id": SEATGEEK_CLIENT_ID})
            evs = json.loads(http_get("https://api.seatgeek.com/2/events?" + q)).get("events", [])
            print(f"SeatGeek API: {len(evs)} events, "
                  + ", ".join(f"{(e.get('datetime_local') or '')[:10]}=${(e.get('stats') or {}).get('lowest_price')}" for e in evs))
        except Exception as e:
            print(f"SeatGeek API failed: {e}")
    else:
        print("SeatGeek API: no client id set")


# --------------------------- 3. forums / feeds -----------------------------
def parse_feed(xml_text):
    root = ET.fromstring(xml_text)
    atom = "{http://www.w3.org/2005/Atom}"
    items = []
    for e in root.iter(atom + "entry"):
        link = e.find(atom + "link")
        items.append({
            "id": e.findtext(atom + "id") or "",
            "title": visible_text(e.findtext(atom + "title") or ""),
            "body": visible_text(e.findtext(atom + "content") or e.findtext(atom + "summary") or ""),
            "link": link.get("href") if link is not None else "",
        })
    for e in root.iter("item"):
        items.append({
            "id": e.findtext("guid") or e.findtext("link") or "",
            "title": visible_text(e.findtext("title") or ""),
            "body": visible_text(e.findtext("description") or ""),
            "link": e.findtext("link") or "",
        })
    return items


def check_feeds(state, first_run):
    seen = set(state.get("seen_posts", []))
    for url in FEEDS:
        try:
            items = parse_feed(http_get(url))
        except Exception as e:
            print(f"Feed failed ({url[:60]}...): {e}")
            continue
        for it in items:
            uid = it["id"] or it["link"]
            if not uid or uid in seen:
                continue
            seen.add(uid)
            text = f"{it['title']} {it['body']}"
            if not first_run and RE_ARTIST.search(text) and RE_TICKET.search(text) and RE_SHOW.search(text):
                notify("Possible ticket post", it["title"][:150], it["link"], "high", "speech_balloon")
        time.sleep(2)  # be polite to Reddit
    state["seen_posts"] = list(seen)[-1500:]


# --------------------------------- main ------------------------------------
def main():
    if "--test" in sys.argv:
        notify("ticket-watch test", "If you can read this, alerts are working.", priority="default", tags="white_check_mark")
        return
    if "--probe" in sys.argv:
        probe()
        return
    state = load_state()
    first_run = not state.get("initialized")
    for fn in (check_official, check_seatgeek, check_price_pages, check_feeds):
        try:
            fn(state, first_run)
        except Exception as e:
            print(f"{fn.__name__} failed: {e}")
    if first_run:
        notify("ticket-watch is running", "Baseline saved. You'll be alerted on changes from now on.", tags="white_check_mark")
    state["initialized"] = True
    state["last_run"] = datetime.now().isoformat(timespec="seconds")
    save_state(state)


if __name__ == "__main__":
    main()

# Cron (every 10 minutes; edit the path):
#   */10 * * * * cd ~/ticket-watch && NTFY_TOPIC=xxx SEATGEEK_CLIENT_ID=yyy /usr/bin/python3 ticket_watch.py >> log.txt 2>&1
