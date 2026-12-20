#!/usr/bin/env python3
"""Poll RSSHub for each X account and forward new posts to Telegram chats.
Stdlib only. State per account = {"last": newest id, "seen": [recent ids]}.
The seen-set (not just the last id) is what guarantees no repeating tweets:
an item whose id is already in seen is never posted again, even if the
feed window shifts or the last-seen tweet drops out of the feed.
On first run for an account it seeds state WITHOUT posting (avoids flooding
the channel with old tweets), then posts only new items after that.
Paid-partnership / ad tweets (disclosed in the tweet text) are skipped:
they are marked seen but never posted.
"""
import io, json, os, re, sys, time, urllib.request, urllib.parse
import xml.etree.ElementTree as ET

BASE = os.environ.get("RSSHUB_BASE", "http://rsshub:1200").rstrip("/")
KEY = os.environ.get("RSSHUB_ACCESS_KEY", "")
TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHATS = [c.strip() for c in os.environ["TELEGRAM_CHAT_IDS"].split(",") if c.strip()]
ACCOUNTS = [a.strip().lstrip("@") for a in os.environ["X_ACCOUNTS"].split(",") if a.strip()]
POLL = int(os.environ.get("POLL_SECONDS", "300"))
STATE_FILE = os.environ.get("STATE_FILE", "/data/state.json")
MAX_SEEN = 300
MAX_POST_PER_ACCOUNT = 10  # cap per run; genuine backlog drains over later runs

# --- Paid-partnership / ad filter -------------------------------------
# Phrases matched as plain substrings (case-insensitive) and hashtags
# matched as whole tokens, so "#ad" does not fire on "#advice".
AD_PHRASES = ["paid partnership", "paid promotion", "sponsored post",
              "promo code", "discount code", "use code",
              "rainbet", "stake.com", "bet365", "draftkings", "fanduel",
              "betmgm", "prizepicks"]
AD_TAGS = ["#ad", "#sponsored", "#paidpartnership", "#paidpromotion"]
_extra = os.environ.get("AD_MARKERS", "")
if _extra:
    for m in _extra.split(","):
        m = m.strip().lower()
        if not m:
            continue
        (AD_TAGS if m.startswith("#") else AD_PHRASES).append(m)

def is_ad(text):
    t = (text or "").lower()
    if any(p in t for p in AD_PHRASES):
        return True
    tokens = re.findall(r"#\w+", t)
    return any(tag in tokens for tag in AD_TAGS)

# --- OCR bet-slip screening -------------------------------------------
# Betting slips are images; their text is invisible to the filters above.
# When tesseract + Pillow are available (the workflow installs them), OCR
# the first image of each new post and screen the recognised text.
try:
    from PIL import Image
    import pytesseract
    OCR_OK = True
except Exception:
    OCR_OK = False

BET_BRANDS = ["rainbet", "stake.com", "bet365", "draftkings", "fanduel",
              "betmgm", "prizepicks"]
BET_PHRASES = ["my bets", "total odds", "potential win", "cashed out",
               "cash out", "ticket id", "bet slip", "betslip"]

def is_betslip(ocr):
    t = (ocr or "").lower()
    if any(b in t for b in BET_BRANDS):
        return True
    hits = sum(1 for p in BET_PHRASES if p in t)
    return hits >= 2

def image_variants(url):
    """Yield the URL plus pbs.twimg.com size variants: the exact URL the
    feed carries sometimes 404s while another size of the same image
    works, and a 404 must not silently disable screening."""
    yield url
    if "pbs.twimg.com" in url:
        base = re.sub(r":\w+$", "", url.split("?")[0])
        seen_q = set()
        for name in ("orig", "large", "medium"):
            v = f"{base}?format=jpg&name={name}"
            if v != url and v not in seen_q:
                seen_q.add(v)
                yield v

def ocr_images(item):
    """OCR up to the first 3 images of a post, trying URL variants.
    Returns the combined recognised text ("" if nothing could be read)."""
    if not OCR_OK or not item.get("imgs"):
        return ""
    texts = []
    for url in item["imgs"][:3]:
        got = None
        for cand in image_variants(url):
            try:
                got = fetch(cand)
                break
            except Exception as e:
                print(f"OCR image fetch failed: {cand} ({e})", flush=True)
        if got is None:
            continue
        try:
            img = Image.open(io.BytesIO(got))
            texts.append(pytesseract.image_to_string(img) or "")
        except Exception as e:
            print(f"OCR failed for {item['id']}: {e}", flush=True)
    return "\n".join(texts)

# --- Telegram ----------------------------------------------------------
def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "x-feeds-poller/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()

FX_HOSTS = {
    "x.com": "fixupx.com",
    "www.x.com": "fixupx.com",
    "twitter.com": "fxtwitter.com",
    "www.twitter.com": "fxtwitter.com",
}
TRACKING_PARAMS = {"s", "t"}

def fxembed_url(url):
    """Return an FxEmbed preview URL for X/Twitter status links, or None."""
    try:
        p = urllib.parse.urlparse((url or "").strip())
    except Exception:
        return None
    if p.scheme not in ("http", "https"):
        return None
    new_host = FX_HOSTS.get((p.hostname or "").lower())
    if not new_host or not re.search(r"/status/\d+", p.path):
        return None
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
         if k.lower() not in TRACKING_PARAMS]
    return urllib.parse.urlunparse((
        "https", new_host, p.path, "", urllib.parse.urlencode(q), ""
    ))

def fxembed_stats(link):
    """Fetch Discord-style engagement stats from FxEmbed; fail open."""
    m = re.search(r"/status/(\d+)", link or "")
    if not m or not fxembed_url(link):
        return ""
    try:
        req = urllib.request.Request(
            f"https://api.fxtwitter.com/2/status/{m.group(1)}",
            headers={"User-Agent": "x-feeds-poller/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read())
        if data.get("code") != 200:
            return ""
        st = data.get("status") or {}
        def n(key):
            v = st.get(key)
            return f"{v:,}" if isinstance(v, int) else None
        bits = []
        if n("replies") is not None:
            bits.append(f"💬 {n('replies')}")
        if n("reposts") is not None:
            bits.append(f"🔁 {n('reposts')}")
        if n("likes") is not None:
            bits.append(f"❤️ {n('likes')}")
        if n("views") is not None:
            bits.append(f"👁 {n('views')}")
        return "  ".join(bits)
    except Exception as e:
        print(f"FxEmbed stats fetch failed for {link}: {e}", flush=True)
        return ""

def format_post(acct, title, link, max_len=4096):
    fx = fxembed_url(link)
    header = f"@{acct}"
    stats = fxembed_stats(link) if fx else ""
    # Show the original X link in the message text, but tell Telegram to
    # preview the FxEmbed URL so the rich content/stats render.
    footer = link
    fixed = [header, stats, footer]
    budget = max(0, max_len - sum(len(x) for x in fixed if x) - 3)
    clean_title = (title or "").strip()
    if len(clean_title) > budget:
        clean_title = (clean_title[:max(0, budget - 1)].rstrip() + "…") if budget > 0 else ""
    parts = [p for p in (header, clean_title, stats, footer) if p]
    return "\n".join(parts)[:max_len], fx

def _send_payload(chat, text, preview_url=None, legacy_preview=False):
    # chat may be "chat_id" or "chat_id:thread_id" (Telegram topic in a forum group)
    parts = str(chat).split(":")
    payload = {
        "chat_id": parts[0], "text": text,
    }
    if legacy_preview:
        payload["disable_web_page_preview"] = "false"
    else:
        preview_opts = {"is_disabled": False}
        if preview_url:
            preview_opts["url"] = preview_url
        payload["link_preview_options"] = json.dumps(preview_opts)
    if len(parts) > 1 and parts[1]:
        payload["message_thread_id"] = parts[1]
    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())

def send(chat, text, preview_url=None):
    try:
        return _send_payload(chat, text, preview_url=preview_url)
    except Exception as e:
        print(f"link_preview_options send failed ({e}); retrying with legacy preview payload", flush=True)
        return _send_payload(chat, text, legacy_preview=True)

# --- State -------------------------------------------------------------
def norm_state(raw):
    """Accept both the legacy format {acct: last_id} and the new
    {acct: {"last": id, "seen": [ids]}}. Legacy entries are flagged so the
    next poll re-seeds silently instead of re-posting the whole feed."""
    out = {}
    for k, v in (raw or {}).items():
        if isinstance(v, dict):
            seen = [s for s in v.get("seen", []) if s]
            last = v.get("last")
            if last and last not in seen:
                seen.append(last)
            out[k] = {"last": last, "seen": seen[-MAX_SEEN:]}
        elif v:
            out[k] = {"last": v, "seen": [v], "legacy": True}
    return out

def load_state():
    try:
        with open(STATE_FILE) as f:
            return norm_state(json.load(f))
    except Exception:
        return {}

def save_state(s):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, STATE_FILE)

# --- Polling -----------------------------------------------------------
def items_for(account):
    q = f"?key={KEY}" if KEY else ""
    url = f"{BASE}/twitter/user/{urllib.parse.quote(account)}{q}"
    root = ET.fromstring(fetch(url))
    out = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        title = (it.findtext("title") or "").strip()
        guid = (it.findtext("guid") or link).strip()
        raw_desc = it.findtext("description") or ""
        desc = re.sub(r"<[^>]+>", " ", raw_desc)
        imgs = re.findall(r'<img[^>]+src="([^"]+)"', raw_desc)
        out.append({"id": guid, "link": link, "title": title, "desc": desc,
                    "imgs": imgs})
    return out  # RSSHub returns newest first

def status_num(item_id):
    m = re.search(r"/status/(\d+)", item_id or "")
    return int(m.group(1)) if m else None

def poll_once(state):
    for acct in ACCOUNTS:
        try:
            items = items_for(acct)
        except Exception as e:
            print(f"[{acct}] fetch failed: {e}", flush=True); continue
        if not items:
            continue
        feed_ids = [it["id"] for it in items]
        entry = state.get(acct)
        if entry is None:
            state[acct] = {"last": feed_ids[0], "seen": feed_ids[-MAX_SEEN:]}
            save_state(state)
            print(f"[{acct}] seeded at {feed_ids[0]} (no flood)", flush=True); continue
        if entry.pop("legacy", False):
            # Migrating from the old last-id-only format: absorb the whole
            # current feed into seen WITHOUT posting, so nothing repeats.
            entry["seen"] = list(dict.fromkeys(entry["seen"] + feed_ids))[-MAX_SEEN:]
            entry["last"] = feed_ids[0]
            save_state(state)
            print(f"[{acct}] state migrated, re-seeded at {feed_ids[0]} (no flood)", flush=True); continue
        seen = set(entry["seen"])
        seen_nums = [n for n in (status_num(s) for s in seen) if n]
        newest_seen = max(seen_nums) if seen_nums else 0
        new, absorbed = [], 0
        for it in items:
            if it["id"] in seen:
                continue
            num = status_num(it["id"]) or status_num(it["link"])
            if num and num <= newest_seen:
                # Older than everything already handled: the feed window
                # suddenly widened into deep history. Never post these;
                # the guard re-absorbs them silently every run, so they
                # are deliberately kept out of seen (which must stay recent).
                absorbed += 1
            else:
                new.append(it)
        if absorbed:
            print(f"[{acct}] absorbed {absorbed} old item(s) without posting", flush=True)
        new.sort(key=lambda it: status_num(it["id"]) or status_num(it["link"]) or 0)
        if len(new) > MAX_POST_PER_ACCOUNT:
            print(f"[{acct}] {len(new)} new items; posting oldest {MAX_POST_PER_ACCOUNT} this run, rest next run", flush=True)
            new = new[:MAX_POST_PER_ACCOUNT]
        handled_ids = []
        for it in new:  # oldest new first
            if is_ad(it["title"]) or is_ad(it.get("desc", "")) or is_ad(it["link"]):
                print(f"[{acct}] skipped paid partnership {it['id']}", flush=True)
                handled_ids.append(it["id"])
                continue
            slip_text = ocr_images(it)
            if slip_text and is_betslip(slip_text):
                print(f"[{acct}] skipped bet slip (OCR) {it['id']}", flush=True)
                handled_ids.append(it["id"])
                continue
            text, fx = format_post(acct, it["title"], it["link"])
            delivered = True
            for chat in CHATS:
                try:
                    send(chat, text, preview_url=fx)
                except Exception as e:
                    delivered = False
                    print(f"[{acct}] send to {chat} failed: {e}", flush=True)
            if delivered:
                handled_ids.append(it["id"])
                print(f"[{acct}] posted {it['id']}", flush=True)
                time.sleep(3)
            else:
                print(f"[{acct}] will retry {it['id']} next run", flush=True)
        # Only mark items seen once they were posted or intentionally
        # skipped. Send failures stay unseen so the next run retries them.
        entry["seen"] = list(dict.fromkeys(entry["seen"] + handled_ids))[-MAX_SEEN:]
        handled_nums = [(status_num(i), i) for i in handled_ids]
        handled_nums = [(n, i) for n, i in handled_nums if n]
        if handled_nums:
            top_num, top_id = max(handled_nums)
            if top_num > newest_seen:
                entry["last"] = top_id
        save_state(state)

def main():
    state = load_state()
    if os.environ.get("ONCE") == "1":
        print(f"OCR screening: {'on' if OCR_OK else 'off'}", flush=True)
        poll_once(state); return
    print(f"Polling {ACCOUNTS} -> {CHATS} every {POLL}s", flush=True)
    while True:
        poll_once(state)
        time.sleep(POLL)

if __name__ == "__main__":
    main()
