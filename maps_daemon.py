#!/usr/bin/env python3
'''
maps_daemon.py — the job daemon (rebuilt 2026-11-29).

GitHub Actions (or your PC) runs ONE pass per invocation:
  1. pops ONE job from the Redis `jobs:find` queue and runs it
       type "find"      -> local business scraping on Google Maps
       type "discovery" -> web_discovery.process_job (company contacts)
       type "fbscrape"  -> fb_scraper_job.process_job (Facebook people/pages)
  2. if the queue was empty, runs ONE /fresh tick (new-store watcher)
  3. clears the user's `inflight:{user_id}` marker when the job ends

Everything stateful lives in Redis; nothing persists on the runner.

Other modules import helpers from here:
  web_discovery.py     -> md.redis, redis_get, send_telegram, send_telegram_document
  fb_scraper_job.py    -> same, plus asyncio.run(fb_scraper.verify_session_report())
  certstream_watcher.py-> make_session, store_first_cert, quick_store_check,
                          is_provably_old, STORE_DOMAIN_RE, CRTSH_INFRA_LABELS,
                          redis_get, redis_sadd, redis_sismember, send_telegram

Env:
  UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN   (required)
  SCRAPER_BOT_TOKEN                                   (required)
  CRTSH_RELAY_URL          optional crt.sh relay      (default https://crt.sh/json)
  RUN_MODE                 once (default, GitHub) | loop (local PC)
  GM_COOKIES_PATH          default ./gm_cookies.json  (Cookie-Editor export)
'''

import html as htmlmod
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import requests

# ------------------------------------------------------------------
# Environment (.env) loading — LOCAL WINDOWS FIX
# ------------------------------------------------------------------
def _load_dotenv_files():
    """Load .env from the project root (the folder holding THIS file) and, as
    a fallback, its parent — never from the unpredictable current working
    directory (double-clicking a .bat from Explorer used to start the daemon
    in C:\\Windows\\System32, so the .env next to the script was never found).
    Real environment variables always win (override=False), so GitHub Actions
    secrets and Vercel env vars are never clobbered."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return False
    root = Path(__file__).resolve().parent
    load_dotenv(root / ".env", override=False)
    load_dotenv(root.parent / ".env", override=False)
    return True

_DOTENV_AVAILABLE = _load_dotenv_files()

BASE_DIR = Path(__file__).resolve().parent


# ── Browser environment overrides (Termux / proot / custom Chrome) ──
def is_termux():
    """True when running in the Termux app on Android (not inside proot)."""
    return os.environ.get("PREFIX", "").startswith("/data/data/com.termux")


def browser_executable():
    """Custom Chromium/Chrome path: env var wins, then Termux's pkg chromium.
    Returns "" when the default Playwright browser should be used."""
    exe = os.environ.get("BROWSER_EXECUTABLE", "").strip()
    if exe:
        return exe
    termux_chromium = "/data/data/com.termux/files/usr/bin/chromium"
    if is_termux() and os.path.exists(termux_chromium):
        return termux_chromium
    return ""


def headless_default():
    """HEADLESS=1 forces headless; Termux without a display defaults to it."""
    if os.environ.get("HEADLESS", "").strip().lower() in ("1", "true", "yes"):
        return True
    if is_termux() and not os.environ.get("DISPLAY"):
        return True
    return False

REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
BOT_TOKEN = os.environ.get("SCRAPER_BOT_TOKEN", "")
CRTSH_BASE = os.environ.get("CRTSH_RELAY_URL", "https://crt.sh/json").rstrip("/")
RUN_MODE = os.environ.get("RUN_MODE", "once").lower()
GM_COOKIES_PATH = os.environ.get("GM_COOKIES_PATH", str(BASE_DIR / "gm_cookies.json"))
LOOP_SECONDS = int(os.environ.get("DAEMON_LOOP_SECONDS", "120"))
MAX_JOB_SECONDS = int(os.environ.get("DAEMON_MAX_JOB_SECONDS", str(23 * 60)))
# Whole-runner budget: after finishing a job, the daemon immediately starts
# the NEXT queued job if enough budget remains (one Actions pass used to run
# exactly ONE job - that was the "big delay before my job" the user hit).
RUN_BUDGET_SECONDS = int(os.environ.get("DAEMON_RUN_BUDGET_SECONDS", str(26 * 60)))
RUN_DEADLINE = None


def _job_budget(started):
    """Per-job time cap, squeezed by the whole-runner deadline."""
    cap = MAX_JOB_SECONDS
    if RUN_DEADLINE is not None:
        cap = min(cap, max(90, int(RUN_DEADLINE - started)))
    return cap

JOBS_KEY = "jobs:find"
FRESH_CONFIG_KEY = "fresh:config"
FRESH_PROCESSED_KEY = "fresh:processed"
FRESH_SWEEP_KEY = "fresh:sweep"          # {"i": n} — which a-z0-9 crt.sh slice next
FRESH_AGE_CHECKS_PER_RUN = int(os.environ.get("FRESH_AGE_CHECKS_PER_RUN", "20"))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# Matches a single-label myshopify store host. certstream_watcher strips
# leading "*." and "." before matching, so anchor at the start.
STORE_DOMAIN_RE = re.compile(r"^([a-z0-9][a-z0-9\-]{1,60})\.myshopify\.com$")
CRTSH_INFRA_LABELS = {
    "www", "shop", "shops", "store", "stores", "checkout", "cdn", "api",
    "mail", "email", "blog", "help", "support", "admin", "app", "apps",
    "dev", "staging", "test", "m", "mobile", "news", "status",
}

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
EMAIL_BAD = ("sentry", "example", "wixpress", "schema.org", "yourdomain",
             "domain.com", "email.com", "@2x", "@3x", ".png", ".jpg",
             ".jpeg", ".gif", ".webp", ".svg", ".css", ".js", "godaddy",
             "w3.org", "gstatic", "googleapis", "cloudflare")
PASSWORD_HINTS = re.compile(
    r"shopify-section-password|enter\s+(?:using\s+)?password|opening soon|"
    r"will be back soon|store is currently password|this shop is password", re.I)


# ------------------------------------------------------------------
# Redis (Upstash REST)
# ------------------------------------------------------------------

def redis(*args):
    if not REDIS_URL or not REDIS_TOKEN:
        return None
    payload = [str(a) for a in args]
    headers = {"Authorization": f"Bearer {REDIS_TOKEN}"}
    for attempt in range(3):
        try:
            r = requests.post(REDIS_URL, headers=headers, json=payload, timeout=15)
            d = r.json()
            err = d.get("error")
            if err:
                print(f"  redis error on {payload[0]}: {err}")
                return None
            return d.get("result")
        except Exception as e:
            if attempt == 2:
                print(f"  redis unreachable: {e}")
                return None
            time.sleep(1.5 * (attempt + 1))


def redis_get(key):
    return redis("GET", key)


def redis_set(key, value, *extra):
    return redis("SET", key, value, *extra)


def redis_sadd(key, *members):
    if not members:
        return None
    return redis("SADD", key, *members)


def redis_sismember(key, member):
    return bool(redis("SISMEMBER", key, member))


def redis_del(*keys):
    if not keys:
        return None
    return redis("DEL", *keys)


# ------------------------------------------------------------------
# Telegram
# ------------------------------------------------------------------

def tg_call(method, payload, timeout=25):
    if not BOT_TOKEN:
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
                          json=payload, timeout=timeout)
        return r.json()
    except Exception as e:
        print(f"  telegram {method} failed: {e}")
        return None


def _tg_advice(description):
    """Translate a Telegram API error into the exact fix, so a delivery
    failure is never a silent dead end again."""
    d = str(description or "").lower()
    if "unauthorized" in d:
        return ("  -> SCRAPER_BOT_TOKEN was REJECTED (401 Unauthorized). This daemon is still "
                "using the OLD bot token. Fix: GitHub repo -> Settings -> Secrets and "
                "variables -> Actions -> update SCRAPER_BOT_TOKEN with the NEW token from "
                "@BotFather, and update the same variable in your local PC environment, "
                "then re-run.")
    if "forbidden" in d or "blocked" in d:
        return ("  -> Telegram refused to message this chat (403). Open the NEW bot in "
                "Telegram and press /start first - a bot can only message a user who "
                "has started it.")
    if "chat not found" in d:
        return ("  -> 'chat not found': this job was queued from a different bot/account. "
                "Press /start on the NEW bot and run the search again so the job carries "
                "the right chat id.")
    return ""


def verify_bot_token():
    """Prove the token works BEFORE burning a whole job. Returns True/False.
    A wrong/revoked token makes every result undeliverable, so the daemon
    refuses to run instead of scraping for 20 minutes and dropping everything."""
    if not BOT_TOKEN:
        print("SCRAPER_BOT_TOKEN is EMPTY - no results can be delivered. "
              "Set the secret (GitHub Actions) or env var (local PC).")
        return False
    try:
        d = requests.get(f"https://api.telegram.org/bot{BOT_TOKEN}/getMe",
                         timeout=15).json()
    except Exception as e:
        print(f"Token check failed (network): {e}")
        return False
    if d.get("ok"):
        me = d["result"]
        print(f"Telegram token OK - bot @{me.get('username')} (id {me.get('id')})")
        return True
    print("!" * 60)
    print("TELEGRAM REJECTED SCRAPER_BOT_TOKEN:", d.get("description"))
    print(_tg_advice(d.get("description")))
    print("!" * 60)
    return False


def send_telegram(chat_id, text):
    if not chat_id:
        print("  telegram skipped: empty chat_id!")
        return
    text = str(text)
    for i in range(0, len(text), 3900):
        d = tg_call("sendMessage", {
            "chat_id": chat_id,
            "text": text[i:i + 3900],
            "disable_web_page_preview": True,
        })
        ok = bool(d and d.get("ok"))
        if ok:
            print("  telegram to chat " + str(chat_id) + ": OK")
        else:
            desc = (d or {}).get("description")
            print("  telegram to chat " + str(chat_id) + ": FAILED " + str(desc))
            advice = _tg_advice(desc)
            if advice:
                print(advice)
        time.sleep(0.4)


def send_telegram_document(chat_id, path, caption=None):
    if not chat_id or not BOT_TOKEN:
        return False
    path = str(path)
    if not os.path.exists(path):
        return False
    try:
        with open(path, "rb") as f:
            data = {"chat_id": str(chat_id)}
            if caption:
                data["caption"] = str(caption)[:1024]
            r = requests.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                data=data, files={"document": f}, timeout=90)
        d = r.json()
        if not d.get("ok"):
            print(f"  sendDocument failed: {d.get('description')}")
        else:
            print(f"  telegram document to chat {data['chat_id']}: OK")
        return bool(d.get("ok"))
    except Exception as e:
        print(f"  sendDocument error: {e}")
        return False


# ------------------------------------------------------------------
# HTTP session + crt.sh
# ------------------------------------------------------------------

def make_session():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
    return s


def crtsh_query(session, query, timeout=35):
    url = f"{CRTSH_BASE}?q={quote_plus(query)}&output=json"
    for attempt in range(3):
        try:
            r = session.get(url, timeout=timeout)
            if r.status_code == 200:
                try:
                    return r.json()
                except Exception:
                    return None
            time.sleep(3 * (attempt + 1))
        except Exception:
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    return None


def store_first_cert(session, domain):
    """True birthday of a store host = its OLDEST certificate ever (crt.sh
    includes expired certs). Returns an aware datetime, or None on failure
    (a later tick / the other watcher will retry)."""
    rows = crtsh_query(session, domain)
    if not rows:
        return None
    earliest = None
    for row in rows:
        nb = row.get("not_before")
        if not nb:
            continue
        try:
            dt = datetime.fromisoformat(nb.replace("Z", "+00:00"))
        except Exception:
            continue
        if earliest is None or dt < earliest:
            earliest = dt
    return earliest


# ------------------------------------------------------------------
# Store liveness + prove-it's-not-old veto
# ------------------------------------------------------------------

def quick_store_check(domain):
    info = {"status": "dead", "custom_domain": "", "title": "",
            "email": "", "copyright_year": None}
    try:
        r = requests.get(f"https://{domain}", headers={"User-Agent": UA},
                         timeout=12, allow_redirects=True)
    except Exception:
        return info
    if r.status_code != 200:
        return info
    final_host = urlparse(r.url).netloc.lower().replace("www.", "")
    if final_host and final_host != domain:
        info["custom_domain"] = final_host
    text = r.text[:400000]
    m = re.search(r"<title[^>]*>([^<]{2,140})", text, re.I)
    if m:
        info["title"] = htmlmod.unescape(m.group(1)).strip()
    body = re.sub(r"<script[\s\S]*?</script>", " ", text)
    body = re.sub(r"<style[\s\S]*?</style>", " ", body)
    body = htmlmod.unescape(re.sub(r"<[^>]+>", " ", body))
    for e in EMAIL_RE.findall(body):
        e = e.strip(".,;:()[]\"'").lower()
        if any(b in e for b in EMAIL_BAD):
            continue
        info["email"] = e
        break
    cy = re.search(r"(?:©|&copy;|copyright)[^\d]{0,15}((?:19|20)\d{2})", text + " " + body, re.I)
    if cy:
        try:
            info["copyright_year"] = int(cy.group(1))
        except Exception:
            pass
    info["status"] = "locked" if PASSWORD_HINTS.search(text) else "live"
    return info


def is_provably_old(session, domain, max_age_days, custom_domain="",
                    copyright_year=None):
    """(True, why) when an INDEPENDENT source proves the store is older than
    max_age_days — used to veto renewal certs of ancient stores. crt.sh
    alone lies when its history has gaps; copyright years and the Wayback
    Machine don't."""
    now = datetime.now(timezone.utc)
    if copyright_year and copyright_year < now.year:
        mid = datetime(copyright_year, 7, 1, tzinfo=timezone.utc)
        if (now - mid).days > max_age_days:
            return True, f"copyright ©{copyright_year}"
    hosts = []
    if custom_domain:
        hosts.append(custom_domain.lower().replace("www.", ""))
    hosts.append(domain)
    for host in hosts:
        if not host:
            continue
        try:
            r = session.get(
                "https://web.archive.org/cdx/search/cdx?url=" + host +
                "&matchType=domain&output=json&fl=timestamp"
                "&filter=statuscode:200&limit=1", timeout=10)
            data = r.json()
            if isinstance(data, list) and len(data) >= 2:
                ts = str(data[1][0])
                snap = datetime.strptime(ts[:8], "%Y%m%d").replace(tzinfo=timezone.utc)
                if (now - snap).days > max_age_days:
                    return True, f"Wayback snapshot since {ts[:8]}"
        except Exception:
            continue
    return False, ""


# ------------------------------------------------------------------
# Cookie-Editor export -> Playwright cookies
# ------------------------------------------------------------------

def load_cookie_editor(path):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, list) or not raw:
        return None
    now = time.time()
    out = []
    for c in raw:
        try:
            if not isinstance(c, dict) or "name" not in c:
                continue
            exp = c.get("expirationDate") or c.get("expires")
            if exp and float(exp) < now:
                continue
            secure = bool(c.get("secure"))
            same_site = (c.get("sameSite") or "unspecified").lower()
            same_site = {"no_restriction": "None", "unspecified": "None",
                         "none": "None", "lax": "Lax",
                         "strict": "Strict"}.get(same_site, "Lax")
            if same_site == "None" and not secure:
                same_site = "Lax"
            entry = {"name": c["name"], "value": c.get("value", ""),
                     "domain": c["domain"], "path": c.get("path", "/"),
                     "httpOnly": bool(c.get("httpOnly")),
                     "secure": secure, "sameSite": same_site}
            if exp:
                entry["expires"] = float(exp)
            out.append(entry)
        except Exception:
            continue
    return out or None


# ------------------------------------------------------------------
# /find — Google Maps local business scrape
# ------------------------------------------------------------------

def _dismiss_consent(page):
    for label in ("Accept all", "I agree", "Accept", "Agree", "Got it",
                  "Reject all", "Decline optional cookies",
                  "Only allow essential cookies"):
        try:
            btn = page.query_selector(f"button:has-text('{label}')")
            if btn and btn.is_visible():
                btn.click()
                time.sleep(random.uniform(1.0, 2.0))
                return True
        except Exception:
            pass
    return False


def _maps_blocked(page):
    url = page.url
    try:
        text = page.inner_text("body").lower()
    except Exception:
        text = ""
    return ("google.com/sorry" in url) or ("unusual traffic" in text) or \
           ("detected unusual traffic" in text)


def _parse_place_panel(page):
    out = {}
    try:
        for sel in ("h1.DUwDvf", "h1.fontHeadlineLarge", '[role="main"] h1'):
            el = page.query_selector(sel)
            if el:
                t = el.inner_text().strip()
                if t and "result" not in t.lower() and len(t) > 1:
                    out["name"] = t
                    break
        el = page.query_selector("div.fontDisplayLarge, span.ceNzKf")
        if el:
            t = el.inner_text().strip()
            if any(ch.isdigit() for ch in t):
                out["rating"] = t
        for sel in ('button[aria-label*="review"]', 'button[aria-label*="Review"]',
                    'span[aria-label*="review"]'):
            el = page.query_selector(sel)
            if el:
                m = re.search(r"([\d,]+)", el.get_attribute("aria-label") or "")
                if m:
                    out["reviews"] = int(m.group(1).replace(",", ""))
                    break
        for btn in page.query_selector_all('button[data-item-id="address"]'):
            t = btn.inner_text().strip()
            if len(t) > 5:
                out["address"] = t
                break
        for btn in page.query_selector_all('button[data-item-id^="phone"]'):
            aria = btn.get_attribute("data-item-id") or ""
            m = re.search(r"phone:tel:([\d+\-\s()]+)", aria)
            if m:
                out["phone"] = m.group(1).strip()
                break
            t = btn.inner_text().strip()
            if t and any(ch.isdigit() for ch in t):
                out["phone"] = t
                break
        for a in page.query_selector_all('a[data-item-id="authority"]'):
            href = a.get_attribute("href")
            if href and href.startswith("http"):
                out["website"] = href
                break
    except Exception as e:
        print(f"    place parse error: {e}")
    for k in ("name", "address", "phone"):
        if out.get(k):
            out[k] = _clean_field(out[k])
    return out



def _website_email(url):
    """First real email on the business\'s own site (home + contact-ish pages).
    No Google budget used — plain HTTP fetches only."""
    if not url:
        return ""
    try:
        base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    except Exception:
        return ""
    pages = [url] + [base + p for p in ("/contact", "/contact-us", "/about")]
    seen = set()
    for u in pages:
        if u in seen:
            continue
        seen.add(u)
        try:
            r = requests.get(u, headers={"User-Agent": UA}, timeout=8,
                             allow_redirects=True)
        except Exception:
            continue
        if r.status_code != 200:
            continue
        text = r.text[:300000]
        text = re.sub(r"<script[\s\S]*?</script>", " ", text)
        text = re.sub(r"<style[\s\S]*?</style>", " ", text)
        text = htmlmod.unescape(re.sub(r"<[^>]+>", " ", text))
        for e in EMAIL_RE.findall(text):
            e = e.strip(".,;:()[]\"'").lower()
            if any(b in e for b in EMAIL_BAD):
                continue
            return e
    return ""


# ── NEW (v12): public socials + WhatsApp links on the business's own site ──
# Plain HTTP only (home + contact/about pages) — no Google budget used.
SOCIAL_LINK_RES = {
    "facebook": r'(?:https?:)?//(?:www\.|m\.|web\.)?facebook\.com/[A-Za-z0-9_.\-]{2,}|(?:https?:)?//(?:www\.)?(?:fb\.com|fb\.me)/[A-Za-z0-9_.\-]{2,}',
    "instagram": r'(?:https?:)?//(?:www\.)?instagram\.com/[A-Za-z0-9_.\-]{2,}',
    "x": r'(?:https?:)?//(?:www\.|mobile\.)?(?:twitter|x)\.com/[A-Za-z0-9_]{2,}',
    "linkedin": r'(?:https?:)?//(?:www\.)?linkedin\.com/(?:company|in)/[A-Za-z0-9_\-%.]{2,}',
    "tiktok": r'(?:https?:)?//(?:www\.)?tiktok\.com/@[A-Za-z0-9_.\-]{2,}',
    "youtube": r'(?:https?:)?//(?:www\.)?youtube\.com/(?:@[A-Za-z0-9_.\-]{2,}|channel/[A-Za-z0-9_\-]{2,}|c/[A-Za-z0-9_.\-]{2,})|(?:https?:)?//youtu\.be/[A-Za-z0-9_\-]{6,}',
    "pinterest": r'(?:https?:)?//(?:www\.)?pinterest\.[a-z.]{2,6}/[A-Za-z0-9_.\-]{2,}',
    "whatsapp": r'(?:https?:)?//(?:wa\.me/\d{6,15}|api\.whatsapp\.com/send\?[^"\'<>\s]{4,}|chat\.whatsapp\.com/[A-Za-z0-9]{6,})',
}
_SOCIAL_PATH_SKIP = {"sharer", "share", "share.php", "sharer.php", "intent", "login",
                     "dialog", "plugins", "plugin", "hashtag", "explore", "watch",
                     "home", "pages", "events", "policies", "privacy", "help",
                     "about", "signup", "settings", "bookmarks", "saved", "login.php"}


def _website_socials(url):
    """First public social-profile / WhatsApp link per platform found on the
    business's own site (home + contact-ish pages). Returns {net: url}."""
    out = {}
    if not url:
        return out
    try:
        base = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    except Exception:
        return out
    pages = [url] + [base + p for p in ("/contact", "/contact-us", "/about", "/about-us")]
    seen = set()
    for u in pages:
        if u in seen or len(out) >= 8:
            continue
        seen.add(u)
        try:
            r = requests.get(u, headers={"User-Agent": UA}, timeout=8,
                             allow_redirects=True)
        except Exception:
            continue
        if r.status_code != 200:
            continue
        html = r.text[:300000]
        for net, pat in SOCIAL_LINK_RES.items():
            if net in out:
                continue
            m = re.search(pat, html, re.I)
            if not m:
                continue
            link = m.group(0)
            if link.startswith("//"):
                link = "https:" + link
            elif not link.startswith("http"):
                link = "https://" + link.lstrip("/")
            if net == "whatsapp":
                if "wa.me" in link or "send?" in link:
                    link = link.split("?")[0]
                out[net] = link
                continue
            seg = urlparse(link).path.strip("/").split("/")
            first = seg[0].lower() if seg and seg[0] else ""
            if not first or first in _SOCIAL_PATH_SKIP:
                continue
            if net == "tiktok" and not first.startswith("@"):
                continue
            out[net] = link
    return out


def _squash(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _clean_field(s):
    """Strip private-use glyphs (Google Maps aria icons like U+Efe7) that
    otherwise leak into reports as invisible junk right after the emoji."""
    return re.sub(r"[-]", " ", str(s or "")).replace("‎", "").strip()


def _mask_email(e):
    if "@" not in (e or ""):
        return e
    local, dom = e.split("@", 1)
    return (local[:1] or "x") + "***@" + dom


def _mask_phone(p):
    digits = re.sub(r"\D", "", p or "")
    return "****" + digits[-4:] if len(digits) >= 4 else "****"



REPORT_FORMAT = os.environ.get("REPORT_FORMAT", "both").lower()  # both | txt | html


def _esc(s):
    return htmlmod.escape(str(s if s is not None else ""))


def write_find_html_report(results, campaign, txt_path, sample_mode=False):
    """Browser version of the /find report — saved next to the .txt file.

    Every piece of info is a live link: tap the phone number to call it,
    the email to write to it, the address to get directions, the globe to
    open the business's own website. Opens on phone or PC, no internet
    needed for the file itself.
    """
    html_path = Path(str(txt_path)).with_suffix(".html")
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    n_email = sum(1 for r in results if r.get("email"))
    n_phone = sum(1 for r in results if r.get("phone"))
    n_web = sum(1 for r in results if r.get("website"))
    n_soc = sum(1 for r in results if r.get("socials"))

    cards = []
    for i, r in enumerate(results, 1):
        name = _esc(r.get("name") or "Unnamed business")
        score = int(r.get("score") or 0)
        hot = '<span class="hot">🔥</span>' if score >= 70 else ""
        maps_url = str(r.get("maps_url") or "")
        address = str(r.get("address") or "")
        if not maps_url and address:
            maps_url = ("https://www.google.com/maps/dir/?api=1&destination=" +
                        quote_plus(address))
        rating = str(r.get("rating") or "")
        reviews = r.get("reviews") or 0
        stars_html = ""
        if rating:
            try:
                v = max(0, min(5, int(round(float(rating)))))
                stars_html = ('<div class="stars">' + "★" * v + "☆" * (5 - v) +
                              ' <b>' + _esc(rating) + '</b>' +
                              ((' · ' + str(int(reviews)) + ' reviews') if reviews else "") +
                              '</div>')
            except Exception:
                pass
        rows = []
        if address:
            rows.append('<a class="row" href="' + _esc(maps_url) + '" target="_blank" rel="noopener">'
                        '<span class="ico">📍</span><span>' + _esc(address) + '</span>'
                        '<span class="go">directions ↗</span></a>')
        phone_disp = _mask_phone(r.get("phone")) if sample_mode else r.get("phone")
        if phone_disp:
            tel = re.sub(r"[\s().\-]+", "", str(phone_disp))
            rows.append('<a class="row" href="tel:' + _esc(tel) + '">'
                        '<span class="ico">📞</span><span>' + _esc(str(phone_disp)) + '</span>'
                        '<span class="go">tap to call ↗</span></a>')
        if not sample_mode:
            _soc = r.get("socials") or {}
            _wa = _soc.get("whatsapp")
            if not _wa and r.get("phone"):
                _d = re.sub(r"\D", "", str(r["phone"]))
                if len(_d) >= 10:
                    _wa = f"https://wa.me/{_d}"
            if _wa:
                rows.append('<a class="row wa" href="' + _esc(_wa) + '" target="_blank" rel="noopener">'
                            '<span class="ico">🟢</span><span>WhatsApp</span>'
                            '<span class="go">chat ↗</span></a>')
            for _net in ("facebook", "instagram", "tiktok", "youtube", "pinterest", "x", "linkedin"):
                _link = _soc.get(_net)
                if _link:
                    _ico = {"facebook": "📘", "instagram": "📸", "tiktok": "🎵",
                            "youtube": "▶️", "pinterest": "📌", "x": "𝕏",
                            "linkedin": "💼"}.get(_net, "🔗")
                    rows.append('<a class="row" href="' + _esc(_link) + '" target="_blank" rel="noopener">'
                                '<span class="ico">' + _ico + '</span><span>' + _net + '</span>'
                                '<span class="go">open ↗</span></a>')
        if r.get("website"):
            w = str(r["website"])
            host = w.split("//")[-1].split("/")[0]
            rows.append('<a class="row" href="' + _esc(w) + '" target="_blank" rel="noopener">'
                        '<span class="ico">🌐</span><span>' + _esc(host) + '</span>'
                        '<span class="go">open site ↗</span></a>')
        email_disp = _mask_email(r.get("email")) if sample_mode else r.get("email")
        if email_disp:
            rows.append('<a class="row" href="mailto:' + _esc(str(email_disp)) + '">'
                        '<span class="ico">📧</span><span>' + _esc(str(email_disp)) + '</span>'
                        '<span class="go">write ↗</span></a>')
        btn = ""
        if maps_url:
            btn = ('<a class="btn" href="' + _esc(maps_url) +
                   '" target="_blank" rel="noopener">Open in Google Maps ↗</a>')
        tier = min(score // 25, 4)
        cards.append('<article class="card"><div class="top">'
                     '<span class="num">#' + str(i) + '</span>'
                     '<h2>' + name + '</h2>'
                     '<span class="score s' + str(tier) + '">' + str(score) + hot + '</span></div>'
                     + stars_html +
                     '<div class="rows">' + "".join(rows) + '</div>' + btn + '</article>')

    head = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>' + _esc(campaign) + ' — ' + str(len(results)) + ' leads</title>'
        '<style>'
        ':root{--bg:#0b1220;--card:#111c33;--line:#1f2c4d;--txt:#e6edf7;--mut:#8ea0bf;--acc:#38bdf8}'
        '*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);'
        'font:15px/1.5 -apple-system,"Segoe UI",Roboto,Arial,sans-serif;padding:28px 14px 60px}'
        'a{color:var(--acc);text-decoration:none}'
        'header{max-width:820px;margin:0 auto 18px}'
        'h1{font-size:22px;margin:0 0 6px}.meta{color:var(--mut);font-size:13px}'
        '.chips{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}'
        '.chip{background:var(--card);border:1px solid var(--line);border-radius:999px;'
        'padding:6px 12px;font-size:13px;color:var(--mut)}.chip b{color:var(--txt)}'
        'main{max-width:820px;margin:0 auto;display:grid;gap:14px}'
        '.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px}'
        '.top{display:flex;align-items:center;gap:10px}'
        '.num{color:var(--mut);font-size:13px;min-width:30px}'
        'h2{font-size:17px;margin:0;flex:1}'
        '.score{background:#123a5e;color:#7dd3fc;border-radius:8px;padding:3px 10px;'
        'font-weight:700;font-size:13px;white-space:nowrap}'
        '.score.s1{background:#3b2f0b;color:#fde047}.score.s2{background:#3a2410;color:#fdba74}'
        '.score.s3{background:#123a5e;color:#7dd3fc}.score.s4{background:#14532d;color:#86efac}'
        '.hot{margin-left:4px}'
        '.stars{color:#fbbf24;margin:8px 0 2px;font-size:14px}.stars b{color:var(--txt)}'
        '.rows{margin-top:8px;display:grid;gap:6px}'
        '.row{display:flex;align-items:center;gap:10px;background:#0b1428;border:1px solid var(--line);'
        'border-radius:10px;padding:10px 12px;color:var(--txt)}'
        'a.row:hover{border-color:var(--acc)}.row.wa{background:#0b3d2e;border-color:#1f5c45}.row.wa .go{color:#4ade80}.row.wa:hover{border-color:#25d366}'
        '.ico{width:22px;text-align:center}'
        '.go{margin-left:auto;color:var(--mut);font-size:12px;white-space:nowrap}'
        '.btn{display:inline-block;margin-top:12px;background:#1d4ed8;color:#fff;'
        'padding:9px 14px;border-radius:10px;font-weight:600;font-size:14px}'
        'footer{max-width:820px;margin:26px auto 0;color:var(--mut);font-size:12px;text-align:center}'
        '</style></head><body>'
    )
    body = (
        '<header><h1>📍 ' + _esc(campaign) + '</h1>'
        '<div class="meta">Generated ' + now + ' · ' + str(len(results)) + ' leads</div>'
        '<div class="chips">'
        '<span class="chip">🏢 <b>' + str(len(results)) + '</b> leads</span>'
        '<span class="chip">📞 <b>' + str(n_phone) + '</b> with phone</span>'
        '<span class="chip">📧 <b>' + str(n_email) + '</b> with email</span>'
        '<span class="chip">🌐 <b>' + str(n_web) + '</b> with website</span>'
        '<span class="chip">🔗 <b>' + str(n_soc) + '</b> with socials</span>'
        '</div></header><main>' + "".join(cards) + '</main>'
        '<footer>Tap 📞 to call · 📧 to write · 📍 for directions · 🌐 to open their site.</footer>'
        '</body></html>'
    )
    html_path.write_text(head + body, encoding="utf-8")
    return html_path


def find_job(data):
    chat_id = str(data.get("chat_id", ""))
    city = str(data.get("city", "")).strip()
    niche = str(data.get("niche", "")).replace("_", " ").strip()
    want = max(1, min(int(data.get("count") or 20), 60))
    rc = data.get("review_cap")
    review_cap = None
    try:
        if rc not in (None, "", "skip"):
            v = int(float(rc))
            if v >= 0:
                review_cap = v
    except (TypeError, ValueError):
        review_cap = None
    sample_mode = bool(data.get("sample_mode"))
    include_seen = bool(data.get("include_seen"))
    job_id = str(data.get("job_id") or f"find-{int(time.time())}")
    campaign = f"{niche} in {city}"
    started = time.time()

    cookies = load_cookie_editor(GM_COOKIES_PATH)
    if not cookies:
        send_telegram(chat_id,
            "⚠️ No gm_cookies.json on this runner — scraping Google Maps "
            "logged-out. If you see a CAPTCHA/blocked message below, add the "
            "GM_COOKIES_JSON secret (Cookie-Editor export of google.com while "
            "logged in).")
    send_telegram(chat_id,
        f"🗺️ Scraping Google Maps: {niche} in {city} (up to {want})...\n"
        "⏱️ A few minutes — each listing is opened live for phone, website "
        "and email.")

    places = []          # accepted listings — filled until EXACTLY `want` (or city runs dry)
    seen_places = []     # parsed-but-already-known listings — auto-filled if the map runs dry
    skipped_seen = 0
    blocked = False
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            _exe = browser_executable()
            browser = p.chromium.launch(
                headless=True,
                executable_path=_exe or None,
                args=["--disable-blink-features=AutomationControlled",
                      "--no-sandbox", "--disable-dev-shm-usage"])
            ctx = browser.new_context(
                viewport={"width": 1366, "height": 900}, user_agent=UA,
                locale="en-GB", timezone_id="Europe/London",
                extra_http_headers={"Accept-Language": "en-GB,en;q=0.9"})
            if cookies:
                try:
                    ctx.add_cookies(cookies)
                except Exception as e:
                    print(f"  could not add gm cookies: {e}")
            page = ctx.new_page()
            try:
                page.goto("https://www.google.com/maps/search/" +
                          quote_plus(f"{niche} in {city}"),
                          wait_until="domcontentloaded", timeout=60000)
                time.sleep(random.uniform(2.0, 3.5))
                _dismiss_consent(page)
                time.sleep(2.0)
                if _maps_blocked(page):
                    blocked = True
                else:
                    try:
                        page.wait_for_selector("a.hfpxzc", timeout=15000)
                    except Exception:
                        pass
                    links = {}       # href -> label (insertion-ordered pool)
                    visited = set()
                    seen_keys = set()
                    scrolls = 0
                    collect_budget = _job_budget(started) - 240
                    visit_budget = _job_budget(started) - 180
                    # PERSISTENT LOOP: keep scrolling + visiting until we have
                    # exactly `want` accepted listings, or the city runs out of
                    # listings / the time budget ends. Filters apply per listing
                    # as it's parsed, so a filtered one never counts toward the
                    # target — the loop simply pulls more.
                    while len(places) < want and \
                            time.time() - started < collect_budget:
                        # 1) grow the candidate pool (scroll the results feed)
                        while len(links) < want * 8 and scrolls < 40 and \
                            time.time() - started < collect_budget:
                            try:
                                cards = page.eval_on_selector_all(
                                    "a.hfpxzc",
                                    "els => els.map(e => ({href: e.href, "
                                    "label: (e.getAttribute('aria-label')||'')}))")
                                for c in cards:
                                    href = c.get("href") or ""
                                    if href.startswith("http") and href not in links:
                                        links[href] = c.get("label") or ""
                            except Exception:
                                pass
                            try:
                                page.mouse.wheel(0, 3200)
                            except Exception:
                                pass
                            time.sleep(random.uniform(1.6, 2.8))
                            scrolls += 1
                        # 2) visit unvisited candidates, filtering as we go
                        fresh = [h for h in links if h not in visited]
                        if not fresh:
                            break          # nothing left in this city to try
                        for href in fresh:
                            if len(places) >= want or                                     time.time() - started > visit_budget:
                                break
                            visited.add(href)
                            try:
                                page.goto(href, wait_until="domcontentloaded",
                                          timeout=45000)
                                time.sleep(random.uniform(1.4, 2.6))
                                info = _parse_place_panel(page)
                            except Exception as e:
                                print(f"    place visit failed: {str(e)[:80]}")
                                continue
                            if not info.get("name"):
                                continue
                            if review_cap is not None and                                     (info.get("reviews") or 0) > review_cap:
                                continue
                            key = "lb:" + _squash(info.get("name")) + "|" + \
                                _squash(info.get("phone") or
                                        info.get("website") or
                                        info.get("address"))
                            if key in seen_keys:
                                continue
                            seen_keys.add(key)
                            # FIX: seen-listing entries must ALSO carry
                            # dedup_id + maps_url — the auto-fill path below
                            # (map exhausted -> top up from seen_places) reuses
                            # them in `places`, and the enrich loop later does
                            # pl["dedup_id"] / pl["maps_url"]. Without this the
                            # backfilled record raised KeyError: 'dedup_id' and
                            # the WHOLE /find job crashed with zero results.
                            info["maps_url"] = href
                            info["dedup_id"] = key
                            if not include_seen and redis("HGET", "seen", key):
                                skipped_seen += 1
                                seen_places.append(info)   # kept for auto-fill
                                continue
                            places.append(info)
                            print(f"    🗺️ {info['name']}")
                        # 3) still short? loop again -> more scrolling + visits
                        if scrolls >= 40 and not [h for h in links if h not in visited]:
                            break
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as e:
        send_telegram(chat_id, f"⚠️ Maps scrape crashed: {str(e)[:300]}")
        return

    if blocked:
        send_telegram(chat_id,
            "🚫 Google Maps blocked this run (unusual traffic / CAPTCHA) - "
            "0 listings scraped. This is a Google block, not an empty city. "
            "Wait ~30-60 min and try again; if it keeps happening, refresh "
            "gm_cookies.json with a fresh Cookie-Editor export while logged in.")
        return

    # Persistent promise: "ask 10 -> get 10". If the map ran dry because
    # everything left was already known, top up from the parsed seen listings
    # (clearly tagged in the report) instead of delivering 1 of 10.
    if not include_seen and len(places) < want and seen_places:
        need = want - len(places)
        for b in seen_places[:need]:
            b["seen_before"] = True
            places.append(b)
        print(f"  find: map dry - auto-including {min(need, len(seen_places))} "
              f"previously-seen listing(s) to reach {want}")

    kept = places   # already filtered inline, persistent until exactly `want`
    if not kept:
        send_telegram(chat_id,
            f"✓ Found listings in {city} — all already scraped before "
            "(or none matched your review cap). Add the word rescan to see "
            f"them again (e.g. /find {city} {niche} {want} rescan).")
        return

    # ── enrich: website email + score ──
    results = []
    for pl in kept:
        if not pl.get("dedup_id"):
            continue   # belt-and-braces: never let a malformed record kill the job
        if time.time() - started > _job_budget(started) - 60:
            break
        email = _website_email(pl.get("website")) if pl.get("website") else ""
        socials = _website_socials(pl.get("website")) if pl.get("website") else {}
        score = 0
        if email:
            score += 25
        if socials:
            score += 5
        if pl.get("phone"):
            score += 15
        if pl.get("website"):
            score += 15
        try:
            if float(pl.get("rating") or 0) >= 4.2:
                score += 10
        except Exception:
            pass
        if (pl.get("reviews") or 999) <= 50:
            score += 10
        rec = {
            "name": pl.get("name", ""),
            "address": pl.get("address", ""),
            "phone": pl.get("phone", ""),
            "website": pl.get("website", ""),
            "rating": pl.get("rating", ""),
            "reviews": pl.get("reviews", 0),
            "email": email,
            "socials": socials,
            "maps_url": pl.get("maps_url", ""),
            "score": score,
            "dedup_id": pl["dedup_id"],
            "seen_before": bool(pl.get("seen_before")),
        }
        results.append(rec)
        redis("HSET", "seen", pl["dedup_id"],
              json.dumps({"ts": datetime.now(timezone.utc).isoformat()}))

    # ── persist leads for /mark, /leads, /campaigns ──
    for rec in results:
        redis("HSET", "leads:status", rec["dedup_id"], json.dumps({
            "name": rec["name"], "phone": rec["phone"], "email": rec["email"],
            "socials": rec.get("socials"),
            "score": rec["score"], "campaign": campaign, "status": "new",
            "updated": datetime.now(timezone.utc).isoformat()[:16],
        }))
        redis("SADD", "status:new", rec["dedup_id"])
        redis("SADD", "campaigns:all", campaign)
        redis("SADD", f"campaign:{campaign}:leads", rec["dedup_id"])

    lastfind = [{
        "index": i + 1, "name": r["name"], "phone": r["phone"],
        "email": r["email"], "score": r["score"], "campaign": campaign,
        "dedup_id": r["dedup_id"],
    } for i, r in enumerate(results)]
    redis_set(f"lastfind:{chat_id}", json.dumps(lastfind))

    # ── report ──
    header = (f"📍 {niche.title()} in {city.title()} — {len(results)} lead(s)"
              f" (scanned {len(places)} listings")
    if review_cap is not None:
        header += f", ≤{review_cap} reviews"
    if skipped_seen > 0:
        header += f", {skipped_seen} already-known skipped"
    header += ")"
    n_backfill = sum(1 for r in results if r.get("seen_before"))
    if n_backfill:
        header += (f"\n🔁 The map ran dry — {n_backfill} listing(s) you already "
                   f"had were auto-included (tagged 🔁) so you get your {want}. "
                   "Add the word rescan next time to include them by default.")
    elif len(results) < want:
        header += (f"\nℹ️ Only {len(results)} unique listings matched your "
                   f"filters in {city} — the map is exhausted, so {want} "
                   "wasn't reachable this run.")
    if sample_mode:
        header += "\n🧪 SAMPLE MODE — contact details are masked."
    header += "\n\nType /mark 1 contacted to track a lead's status."

    lines = [header, ""]
    for i, r in enumerate(results, 1):
        phone = _mask_phone(r["phone"]) if sample_mode else r["phone"]
        email = _mask_email(r["email"]) if sample_mode else r["email"]
        line = (f"[{i}] {r['name']} — score {r['score']}\n"
                f"    📍 {r['address'] or '—'}\n")
        if r["rating"]:
            line += f"    ⭐ {r['rating']}" + \
                (f" ({r['reviews']} reviews)" if r["reviews"] else "") + "\n"
        if phone:
            line += f"    📞 {phone}\n"
            if not sample_mode:
                _wa_digits = re.sub(r"\D", "", str(r["phone"]))
                _wa_link = (r.get("socials") or {}).get("whatsapp") or \
                    (f"https://wa.me/{_wa_digits}" if len(_wa_digits) >= 10 else "")
                if _wa_link:
                    line += f"    🟢 WhatsApp: {_wa_link}\n"
        for _net, _link in (r.get("socials") or {}).items():
            if _net == "whatsapp":
                continue
            line += f"    🔗 {_net}: {_link}\n"
        if r["website"]:
            line += f"    🌐 {r['website']}\n"
        if email:
            line += f"    📧 {email}\n"
        if r["maps_url"]:
            line += f"    🗺️ {r['maps_url']}\n"
        if r.get("seen_before"):
            line += "    🔁 seen before — auto-included (map exhausted)\n"
        lines.append(line.rstrip())
    report = (f"Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} · "
              f"{campaign}\n\n") + "\n\n".join(lines)

    exports_dir = BASE_DIR / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_campaign = re.sub(r"[^a-z0-9]+", "_", campaign.lower())[:40]
    txt_path = exports_dir / f"find_{stamp}_{safe_campaign}.txt"
    txt_path.write_text(report, encoding="utf-8")

    print(f"  find job done: {len(results)} lead(s), sending report to {chat_id}")
    send_telegram(chat_id, report[:3900])

    # ── report files ──
    # Both files are ALWAYS generated. REPORT_FORMAT (both|txt|html, default
    # both) only controls which ones get sent to Telegram:
    #   .txt  = the neat copy-paste report
    #   .html = opens in any browser — tap a phone number to call it, an
    #           email to write to it, an address to get directions, the
    #           globe to open the business's own website.
    html_path = write_find_html_report(results, campaign, txt_path,
                                       sample_mode=sample_mode)
    fmt = REPORT_FORMAT
    if fmt in ("both", "txt"):
        send_telegram_document(chat_id, txt_path,
                               caption=f"📄 TXT report — {len(results)} leads")
    if fmt in ("both", "html") and html_path:
        send_telegram_document(chat_id, str(html_path),
                               caption="🌐 HTML report — open it in your browser; "
                                       "every detail is a clickable link")



# ------------------------------------------------------------------
# /fresh tick — one crt.sh letter-slice + a batch of age-checks per run
# ------------------------------------------------------------------

def fresh_tick():
    cfg_raw = redis_get(FRESH_CONFIG_KEY)
    if not cfg_raw:
        return
    try:
        cfg = json.loads(cfg_raw)
    except Exception:
        return
    chat_id = str(cfg.get("chat_id", ""))
    if not chat_id:
        return
    max_age = int(cfg.get("max_age_days", 30))
    report_cap = max(1, int(cfg.get("count", 15)))

    try:
        sweep = json.loads(redis_get(FRESH_SWEEP_KEY) or "{}")
    except Exception:
        sweep = {}
    letters = "abcdefghijklmnopqrstuvwxyz0123456789"
    i = int(sweep.get("i", 0)) % len(letters)
    letter = letters[i]
    sweep["i"] = i + 1
    redis_set(FRESH_SWEEP_KEY, json.dumps(sweep))

    session = make_session()
    rows = crtsh_query(session, f"%.{letter}.myshopify.com", timeout=45)
    if not rows:
        print(f"  fresh tick: crt.sh gave nothing for letter {letter}")
        return

    domains = {}
    for row in rows:
        nb = row.get("not_before") or ""
        for n in str(row.get("name_value") or "").split("\n"):
            d = n.strip().lower().lstrip("*.").rstrip(".")
            m = STORE_DOMAIN_RE.match(d)
            if not m or m.group(1) in CRTSH_INFRA_LABELS:
                continue
            if d not in domains or nb > domains[d]:
                domains[d] = nb

    unchecked = [d for d in domains if not redis_sismember(FRESH_PROCESSED_KEY, d)]
    checked = 0
    now = datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")

    for d in unchecked:
        if checked >= FRESH_AGE_CHECKS_PER_RUN:
            break
        first = store_first_cert(session, d)
        redis_sadd(FRESH_PROCESSED_KEY, d)
        checked += 1
        if not first:
            continue                      # crt.sh hiccup — next tick retries
        age_days = (now - first).days
        if age_days > max_age:
            print(f"  fresh tick: {d} renewal of a {age_days}d-old store — skipped")
            continue
        info = quick_store_check(d)
        old, why = is_provably_old(session, d, max_age,
                                   info.get("custom_domain", ""),
                                   info.get("copyright_year"))
        if old:
            print(f"  fresh tick: {d} vetoed — provably old: {why}")
            continue
        reported = redis("INCR", f"fresh:reported:{day}") or 0
        if reported > report_cap:
            break
        icon = {"live": "🟢", "locked": "🔒", "dead": "💀"}.get(
            info.get("status"), "❔")
        lines = [
            "⚡ NEW — fresh Shopify store spotted (crt.sh sweep)",
            "",
            f"{d} {icon}",
            f"🎂 {first.strftime('%Y-%m-%d')} ({age_days}d old)",
        ]
        if info.get("custom_domain"):
            lines.append(f"🌐 {info['custom_domain']}")
        if info.get("title"):
            lines.append(f"🏷️ {info['title']}")
        if info.get("email"):
            lines.append(f"📧 {info['email']}")
        lines.append(f"🔗 https://{d}")
        send_telegram(chat_id, "\n".join(lines))
        print(f"  fresh tick: REPORTED {d} ({age_days}d old)")

    print(f"  fresh tick: letter={letter} pool={len(domains)} "
          f"unchecked={len(unchecked)} age-checked={checked}")


# ------------------------------------------------------------------
# Job dispatch
# ------------------------------------------------------------------

def _defer_fb_job(data, target_key, reason, notify=None, rearm_delay=0):
    """Hand an FB job to a queue this machine is not allowed to run.
    Returns True when the job EXPIRED (12h) and was dropped.

    THE REPEATING-MESSAGE FIX (two layers):
    1. `fb_deferred` / `queued_at` are persisted BEFORE the job is pushed
       back to Redis. The old code set them on the local dict AFTER the
       push, so the copy in the queue never carried the flag - every daemon
       (GitHub cron every 10 min, PC/phone loop every 2 min) that popped the
       job saw `fb_deferred` unset and sent the whole "queued for your PC"
       message again. That is the spam you saw after every /menu, /fb,
       anything.
    2. Even the first notice goes through a per-chat rate limit
       (`fb:defermsg:<chat_id>`, NX, 1h TTL), so two daemons racing the same
       job (GitHub + your PC/phone) can never double-send, and a burst of
       rescans can't ping more than once an hour."""
    now = int(time.time())
    chat = str(data.get("chat_id", ""))
    if not data.get("queued_at"):
        data["queued_at"] = now
    if now - int(data.get("queued_at") or now) > 12 * 3600:
        send_telegram(chat,
            "⚠️ Your Facebook search expired: no machine able to run it "
            "picked it up within 12 hours.\n\n"
            "For PC/phone mode: keep the device on with `python maps_daemon.py` "
            "running and your fb_state.json next to it. For cloud mode: check "
            "the FB_STATE_JSON secret and ALLOW_FB_ON_GITHUB, then send the "
            "search again.")
        print(f"  fb job EXPIRED after 12h ({reason})")
        return True
    data.pop("resume_after", None)
    if rearm_delay:
        data["resume_after"] = now + rearm_delay
    first_notice = not data.get("fb_deferred")
    data["fb_deferred"] = True            # MUST be set before the push
    redis("RPUSH", target_key, json.dumps(data))
    if first_notice and notify:
        claimed = redis("SET", f"fb:defermsg:{chat}", "1", "NX", "EX", "3600")
        if claimed == "OK":
            notify()
        else:
            print(f"  fb defer notice for chat {chat} suppressed "
                  "(already sent within the last hour)")
    return False


def handle_job(data):
    jtype = str(data.get("type") or ("find" if data.get("city") else "")).lower()
    uid = str(data.get("user_id") or "")
    try:
        if jtype == "fbscrape":
            # Two run modes, chosen per user in the bot:
            #   pc    (default) - runs on the user's own PC (real fb_state.json).
            #                     GitHub must never touch it: every cloud run
            #                     looks like a brand-new device to Facebook and
            #                     gets the session killed.
            #   cloud           - runs wherever FB_STATE_JSON + a live session
            #                     exist (GitHub Actions needs ALLOW_FB_ON_GITHUB=true
            #                     because cloud IPs get challenged more often).
            runon = str(data.get("runon") or "pc").lower()
            on_github = os.environ.get("GITHUB_ACTIONS") == "true"
            has_state = (BASE_DIR / "fb_state.json").exists()
            cloud_ok_here = has_state and (
                os.environ.get("ALLOW_FB_ON_GITHUB") == "true" or not on_github)

            if runon == "pc":
                if on_github or not has_state:
                    def _notify_queued_for_device():
                        send_telegram(str(data.get("chat_id", "")),
                            "⏳ Your Facebook search is queued for your PC/phone.\n\n"
                            "It starts automatically the moment the daemon runs on a "
                            "device that has your Facebook login (fb_state.json) - your "
                            "PC, or your phone through Termux (setup guide: "
                            "TERMUX_SETUP.md). Keep that device on with "
                            "`python maps_daemon.py` running.\n\n"
                            "First time on that device? Run there:\n"
                            "  python fb_scraper.py login\n"
                            "A Chrome window opens - log in, solve any 'I'm not a "
                            "robot' in that window, press ENTER when the News Feed "
                            "is fully loaded.")
                    _defer_fb_job(data, "jobs:find:fb", "pc-mode",
                                  notify=_notify_queued_for_device)
                    print("  fb job moved to the PC-only queue (jobs:find:fb)")
                    return
                # PC with a live session -> falls through and runs here.

            if runon == "cloud" and not cloud_ok_here:
                # Keep the job warm in the main queue; re-check every ~10 min.
                missing = []
                if not has_state:
                    missing.append("the FB_STATE_JSON secret (your device's fb_state.json)")
                if on_github and os.environ.get("ALLOW_FB_ON_GITHUB") != "true":
                    missing.append("ALLOW_FB_ON_GITHUB=true")
                def _notify_cloud_not_ready():
                    send_telegram(str(data.get("chat_id", "")),
                        "☁️ Cloud Facebook isn't ready on this runner yet — missing: "
                        + " and ".join(missing) + ".\n\n"
                        "The job stays warm and runs automatically once it's set up. "
                        "On your device: `python fb_scraper.py verify` → when it prints "
                        "✅ SESSION OK, paste fb_state.json into the FB_STATE_JSON "
                        "secret and set ALLOW_FB_ON_GITHUB=true.")
                _defer_fb_job(data, JOBS_KEY, "cloud-mode",
                              notify=_notify_cloud_not_ready, rearm_delay=600)
                print("  fb cloud job not runnable here - re-armed for +10 min")
                return
        # Announce EXACTLY which job is starting BEFORE any job-specific
        # message arrives - an older queued /find job must never look like
        # the Facebook job the user just posted.
        _chat = str(data.get("chat_id", ""))
        if _chat and jtype:
            send_telegram(_chat,
                          f"▶️ Starting your {jtype} job ({data.get('job_id')}) now…")
        job_status = {"status": "completed"}
        if jtype == "discovery":
            import web_discovery
            web_discovery.process_job(data)
        elif jtype == "fbscrape":
            import fb_scraper_job
            res = fb_scraper_job.process_job(data)
            if isinstance(res, dict) and res.get("status"):
                job_status = res
        elif jtype == "find":
            find_job(data)
        else:
            send_telegram(str(data.get("chat_id", "")),
                          f"⚠️ Unknown job type '{jtype}' — job skipped.")
            job_status = {"status": "failed"}
        return job_status
    finally:
        # The bot sets inflight:{uid} the moment a job is queued; clear it the
        # moment the job ends so the user is never permanently locked out.
        if uid:
            redis_del(f"inflight:{uid}")


# ------------------------------------------------------------------
# Main loop
# ------------------------------------------------------------------

def _pop_next_job():
    """Pop the next runnable job (dict) or return None.
    Order: PC-only FB queue first (only machines holding a real fb_state.json
    may drain it), then the main queue. FB jobs that were re-armed with a
    resume_after timestamp are put back untouched and treated as "nothing to
    do right now" so we never busy-loop on a job that isn't due yet."""
    has_state = (BASE_DIR / "fb_state.json").exists()
    fb_allowed_here = has_state and (
        os.environ.get("ALLOW_FB_ON_GITHUB") == "true"
        or os.environ.get("GITHUB_ACTIONS") != "true")
    if fb_allowed_here:
        raw = redis("LPOP", "jobs:find:fb")
        if raw:
            try:
                d = json.loads(raw)
                due = int(d.get("resume_after") or 0)
                if due and time.time() < due:
                    redis("RPUSH", "jobs:find:fb", raw)
                    return None
                return d
            except Exception:
                print("  skipped unparseable FB job payload")
    raw = redis("LPOP", JOBS_KEY)
    if not raw:
        return None
    try:
        d = json.loads(raw)
    except Exception:
        print("  skipped unparseable job payload")
        return None
    if not isinstance(d, dict):
        return None
    if str(d.get("type") or "").lower() == "fbscrape":
        due = int(d.get("resume_after") or 0)
        if due and time.time() < due:
            redis("RPUSH", JOBS_KEY, raw)
            return None
    return d


def self_check():
    """`python maps_daemon.py --check` — validates the local setup without
    starting the daemon. Returns True when everything needed is present."""
    ok = True
    print("[1/4] .env loader ......... " +
          ("OK (python-dotenv installed, .env readable)"
           if _DOTENV_AVAILABLE else
           "python-dotenv NOT installed — .env files are unreadable. Fix: pip install python-dotenv"))
    if not _DOTENV_AVAILABLE:
        ok = False

    missing = [v for v in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN")
               if not os.environ.get(v)]
    if missing:
        ok = False
        print("[2/4] Redis variables ..... MISSING: " + ", ".join(missing))
        print("      Fix: copy .env.example to .env in the project folder and")
        print("      paste the values from your Upstash console (Redis -> REST API).")
        print("      On GitHub Actions the same names come from repo Secrets.")
    else:
        print("[2/4] Redis variables ..... present")
        try:
            r = requests.post(REDIS_URL, headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
                              json=["PING"], timeout=15)
            pong = r.json().get("result")
            if str(pong).upper() == "PONG":
                print("[3/4] Redis connection .. OK (PONG)")
            else:
                ok = False
                print(f"[3/4] Redis connection .. FAILED: {r.json().get('error') or r.status_code}")
                print("      Check the URL/token in .env (authentication failure is")
                print("      reported here, never as 'missing variables').")
        except Exception as e:
            ok = False
            print(f"[3/4] Redis connection .. FAILED: {str(e)[:120]} (network error)")

    fb_state = BASE_DIR / "fb_state.json"
    gm_cookies = Path(GM_COOKIES_PATH)
    print(f"[4/4] Session files ....... fb_state.json {'found' if fb_state.exists() else '(absent — FB jobs will wait for a logged-in PC)'} · "
          f"gm_cookies.json {'found' if gm_cookies.exists() else '(absent — Maps scrapes logged-out)'}")
    try:
        import playwright  # noqa: F401
    except ImportError:
        ok = False
        print("      playwright NOT installed — Fix: pip install -r requirements.txt && playwright install chromium")
    print()
    print("SETUP OK — ready to run." if ok else "SETUP INCOMPLETE — fix the items above, then re-run --check.")
    return ok


def main():
    global RUN_DEADLINE
    if len(sys.argv) > 1 and sys.argv[1] in ("--check", "check"):
        sys.exit(0 if self_check() else 1)
    if not REDIS_URL or not REDIS_TOKEN:
        missing = [v for v in ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN")
                   if not os.environ.get(v)]
        print("Missing required environment variables: " + ", ".join(missing))
        print("Fix: copy .env.example to .env in the project folder "
              r"(C:\Users\HP\Desktop\lead-scraper-bot) and fill in the values "
              "from your Upstash console. Or run: python maps_daemon.py --check")
        if not _DOTENV_AVAILABLE:
            print("Note: python-dotenv is not installed — .env cannot be read. "
                  "Run: pip install python-dotenv")
        sys.exit(1)
    if not verify_bot_token():
        print("Refusing to run: with a bad token every scraped result would be "
              "thrown away. Fix SCRAPER_BOT_TOKEN first (see the advice above).")
        sys.exit(1)

    print(f"maps daemon starting — RUN_MODE={RUN_MODE}, "
          f"crtsh={CRTSH_BASE}")
    while True:
        RUN_DEADLINE = time.time() + RUN_BUDGET_SECONDS
        did_any_job = False
        # Keep draining jobs for as long as the runner budget lasts — this is
        # what removes the "I posted X but something else ran first and mine
        # waited 10+ minutes" delay.
        while True:
            data = _pop_next_job()
            if data is None:
                break
            did_any_job = True
            print(f"job {data.get('job_id')} ({data.get('type')}) starting")
            try:
                st = handle_job(data)
                st = (st or {}).get("status", "completed") if isinstance(st, dict) else "completed"
                print(f"job {data.get('job_id')} finished — status: {st}")
                if st not in ("completed",):
                    send_telegram(str(data.get("chat_id", "")),
                        f"🏁 Job {data.get('job_id')} ended with status: {st} — "
                        f"{'results above are partial/empty, not a full success.' if st != 'failed' else 'the job FAILED.'}")
            except Exception as e:
                print(f"job crashed: {e}")
                send_telegram(str(data.get("chat_id", "")),
                              f"⚠️ Job {data.get('job_id')} crashed: "
                              f"{str(e)[:300]}")
                if data.get("user_id"):
                    redis_del(f"inflight:{data['user_id']}")
            if RUN_MODE == "loop":
                break          # loop mode: one job per wake, then sleep
            if time.time() > RUN_DEADLINE - 180:
                print("  runner budget almost up — leaving the rest of the "
                      "queue for the next pass")
                break
        if not did_any_job:
            fresh_tick()
        if RUN_MODE == "once":
            break
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    main()