#!/usr/bin/env python3
"""
fb_scraper.py - Facebook people/pages/posts scraper (v13 - content-inspecting).

WHAT CHANGED IN THIS VERSION (read this first):
  1. SEPARATE LIMITS (the big one):
       --max N          how many QUALIFYING results you want back
       --inspect-max M  how many search-result CANDIDATES the scraper may
                        inspect to find them (default 200)
     Before, --max controlled both, so "give me 20" inspected exactly 20
     cards and stopped. Now it keeps inspecting (up to --inspect-max) until
     it finds 20 that genuinely match, Facebook stops giving results, or a
     real technical limit is hit. Diagnostics report which one happened.
  2. CONTENT INSPECTION, NOT JUST LINK RECOGNITION:
     Every mode now inspects the actual result-card content:
       POSTS:   collects each result card's text + every href in it, expands
                "See more" inside the card, opens the post when needed, reads
                the FULL post text, the real href destinations (so
                DANIAL.myshopify.com or a clickable link whose destination
                contains myshopify.com counts even when the keyword is NOT
                visible as plain text), the exact data-utime timestamp, and
                the AUTHOR profile (kept separate from the post permalink).
       PAGES:   keyword is matched against the card text AND the public
                website link / About info / links embedded in public posts
                surfaced on the search card - not just the Page name.
       PEOPLE:  same - public bio / intro / website link / embedded post
                links on the card all count, not just the profile name.
  3. DOMAIN-AWARE MATCHING:
       keyword "myshopify.com" matches  DANIAL.myshopify.com,
       https://example.myshopify.com, any URL whose HOST contains it.
       Fuzzy (~90%) matching is used for plain-text keywords only, never
       for URLs/domains (avoids false positives).
     Every kept result records WHY it matched (match_type + match_evidence).
  4. ROBUST URL CLASSIFICATION: post permalinks, personal profiles, Pages,
     groups and external sites are kept in SEPARATE buckets - no single
     restrictive regex silently throwing valid links away.
  5. DATE FILTER APPLIED AFTER INSPECTION (posts): candidates are inspected
     first, the real publication timestamp is read, THEN the selected range
     is applied - and the search CONTINUES until the requested count is
     reached or the inspection limit is hit.
  6. DIAGNOSTICS: a counters block (cards detected, anchors extracted,
     candidates inspected, matches, rejects per filter, limit reached, ...)
     is printed, saved into the JSON as "_diag", and shown by the daemon.

Everything else (session handling, login, verify, filters) is unchanged.
"""
import argparse, asyncio, csv, json, random, re, sys, time
from difflib import SequenceMatcher
from urllib.parse import quote_plus, urlparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from playwright.async_api import async_playwright
from rich.console import Console

console = Console()

# ── Windows console safety (fixes UnicodeEncodeError 'charmap'/CP1252) ──
# Diagnostics must never crash the scraper. On Windows, force stdout/stderr
# to REPLACE characters the console cannot encode instead of raising, and
# _print_line() below adds a second layer of protection.
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass


def _print_line(text):
    """Print one diagnostic line. Never raises UnicodeEncodeError: falls back
    to the console encoding with replacement characters (keeps the info)."""
    try:
        console.print(text)
    except UnicodeEncodeError:
        plain = re.sub(r"\[/?[a-z]+\]", "", str(text))
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            print(plain.encode(enc, errors="replace").decode(enc, errors="replace"))
        except Exception:
            print(plain.encode("ascii", errors="backslashreplace").decode("ascii"))
# Anchored to THIS file's folder, never the caller's working directory -
# maps_daemon.py may be started from anywhere.
STATE_FILE = Path(__file__).resolve().parent / "fb_state.json"
DEBUG_DIR = Path(__file__).resolve().parent / "fb_debug"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
]
# Kill the automation tell that Facebook's challenge JS looks for.
STEALTH_INIT = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
)

COUNTRY_NAMES = {
    "GB": ["United Kingdom", "England", "Scotland", "Wales", "Northern Ireland", "London"],
    "US": ["United States", "USA", "California", "New York", "Texas"],
    "DE": ["Germany", "Deutschland", "Berlin", "Munich"],
    "FR": ["France", "Paris", "Lyon"],
    "IN": ["India", "Mumbai", "Delhi", "Bangalore"],
    "BR": ["Brazil", "Brasil", "Sao Paulo", "Rio"],
    "NG": ["Nigeria", "Lagos", "Abuja"],
    "CA": ["Canada", "Toronto", "Vancouver"],
}

EXCLUDED_SLUGS = {
    "home", "profile", "bookmarks", "saved", "notifications", "settings",
    "groups", "events", "marketplace", "watch", "gaming", "pages", "search",
    "help", "login", "recover", "support", "campaign", "donate", "fundraisers",
    "messages", "friends", "reels", "stories", "hashtag", "policies",
    "privacy", "places", "jobs", "ads", "business", "about", "lite",
    "mobile", "logout", "confirm", "checkpoint", "two_step", "error",
}

CONSENT_BUTTONS = [
    'button:has-text("Allow all cookies")',
    'button:has-text("Accept All")',
    'button:has-text("Accept all")',
    'button:has-text("Decline optional cookies")',
    'button:has-text("Only allow essential cookies")',
    'button:has-text("Continue")',
]

MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
MONTH_INDEX = {m.lower(): i + 1 for i, m in enumerate(MONTHS)}

# All user-facing dates and all selected-range boundaries are interpreted
# in Africa/Lagos (per spec). data-utime timestamps are converted into this
# zone before any comparison.
LAGOS = ZoneInfo("Africa/Lagos")

CHALLENGE_URL_BITS = ("checkpoint", "two_step_verification", "confirm", "challenge", "devices")

# ------------------------------------------------------------------
# DIAGNOSTICS (requirement #10): one shared counters block per run.
# ------------------------------------------------------------------
DIAG = {
    "mode": "", "keyword": "", "search_url": "",
    "result_cards_detected": 0, "candidates_inspected": 0,
    "anchors_extracted": 0, "post_urls": 0, "profile_urls": 0,
    "page_urls": 0, "group_urls": 0, "external_urls": 0,
    "see_more_found": 0, "see_more_expanded": 0,
    "keyword_matches": 0, "rejected_no_keyword_match": 0,
    "rejected_date": 0, "rejected_country": 0,
    "rejected_age": 0, "rejected_activity": 0,
    "qualifying_results": 0,
    "inspection_limit": 0, "inspection_limit_reached": False,
    "search_incomplete": False, "incomplete_reason": "",
}


def _diag_bump(key, n=1):
    DIAG[key] = DIAG.get(key, 0) + n


# ------------------------------------------------------------------
# KEYWORD MATCHING (requirement #4/#6): text, URLs, subdomains, fuzzy.
# Returns {"type": ..., "evidence": ...} or None. Never blind-fuzzy URLs.
# ------------------------------------------------------------------
_DOMAINISH_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]*\.[a-z]{2,}$")


def keyword_is_domain(kw):
    k = (kw or "").strip().lower()
    return bool(_DOMAINISH_RE.match(k)) and " " not in k


def _host_matches_keyword(host, kw):
    host = (host or "").lower().split(":")[0]
    host = re.sub(r"^www\.", "", host)
    kw = re.sub(r"^www\.", "", (kw or "").strip().lower())
    if not host or not kw:
        return False
    return host == kw or host.endswith("." + kw) or (("." + kw + ".") in host)


def match_evidence(text, hrefs, keyword):
    """Decide whether a candidate (card or post) is relevant to the keyword.

    Order of checks (cheapest first, all recorded):
      domain keyword -> any href HOST containing it (subdomain-aware)
                     -> plain text mention
      plain keyword  -> exact case-insensitive text
                     -> keyword inside any URL string
                     -> ~90% fuzzy token match (text only, never URLs)
    """
    kw = (keyword or "").strip()
    if not kw:
        return None
    kw_l = kw.lower()
    hrefs = [h for h in (hrefs or []) if h]

    if keyword_is_domain(kw):
        for h in hrefs:
            try:
                host = urlparse(h).netloc
            except Exception:
                continue
            if _host_matches_keyword(host, kw_l):
                return {"type": "domain_in_url", "evidence": h}
        if kw_l in (text or "").lower():
            return {"type": "text", "evidence": kw_l}
        return None

    tl = (text or "").lower()
    if kw_l in tl:
        return {"type": "text", "evidence": kw_l}
    for h in hrefs:
        if kw_l in h.lower():
            return {"type": "keyword_in_url", "evidence": h}
    tokens = re.findall(r"[a-z0-9']{3,}", tl)
    for t in tokens:
        if abs(len(t) - len(kw_l)) <= 3 and \
                SequenceMatcher(None, t, kw_l).ratio() >= 0.90:
            return {"type": "fuzzy_text", "evidence": t}
    return None


# ------------------------------------------------------------------
# URL CLASSIFICATION (requirement #9): keep buckets separate, never one
# restrictive regex that throws valid links away.
# Returns (kind, clean_url): post | profile | page | group | external | fb_other
# ------------------------------------------------------------------
def classify_link(url):
    u = (url or "").split("#")[0]
    if not u:
        return "fb_other", u
    if u.startswith("/"):
        u = "https://www.facebook.com" + u
    try:
        host = urlparse(u).netloc.lower()
        path = urlparse(u).path or "/"
    except Exception:
        return "external", u
    fb = ("facebook.com" in host or host.endswith("fb.com")
          or host.endswith("fb.me"))
    if not fb:
        return "external", u
    if re.match(r"^/permalink\.php", path) or "/posts/" in path \
            or re.search(r"/videos/|/photo(?:\.php)?|/pfbid", path):
        return "post", u
    if "/groups/" in path:
        return "group", u
    if "/pages/" in path:
        return "page", u
    slug = path.strip("/").split("/")[0]
    if slug and slug not in EXCLUDED_SLUGS and not slug.endswith(".php"):
        # /username or /profile.php?id=... - root-level profile-or-page.
        return "profile", u
    return "fb_other", u


def bucket_links(hrefs):
    """Split raw hrefs into the diagnostic buckets + dedup, keeping order."""
    buckets = {"post": [], "profile": [], "page": [], "group": [],
               "external": [], "fb_other": []}
    seen = set()
    for h in hrefs or []:
        kind, clean = classify_link(h)
        _diag_bump("anchors_extracted")
        if clean and clean not in seen:
            seen.add(clean)
            buckets[kind].append(clean)
            if kind + "_urls" in DIAG:
                _diag_bump(kind + "_urls")
    return buckets


# ------------------------------------------------------------------
# Session helpers (unchanged)
# ------------------------------------------------------------------
def session_cookie_names(state_path=STATE_FILE):
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except Exception:
        return set()
    return {c.get("name") for c in data.get("cookies", []) if isinstance(c, dict)}


def state_has_login(state_path=STATE_FILE):
    return {"c_user", "xs"} <= session_cookie_names(state_path)


def cookie_editor_to_playwright(raw):
    """Convert a Cookie-Editor (or similar) JSON export into Playwright
    cookie objects."""
    now = time.time()
    out = []
    for c in raw:
        if not isinstance(c, dict) or "name" not in c:
            continue
        domain = (c.get("domain") or "").lower()
        if "facebook.com" not in domain:
            continue
        exp = c.get("expirationDate") or c.get("expires")
        if exp and float(exp) < now:
            continue
        secure = bool(c.get("secure"))
        same_site = (c.get("sameSite") or "unspecified").lower()
        same_site = {"no_restriction": "None", "unspecified": "None"}.get(
            same_site, same_site.capitalize())
        if same_site == "None" and not secure:
            same_site = "Lax"
        entry = {"name": c["name"], "value": c.get("value", ""),
                 "domain": c["domain"], "path": c.get("path", "/"),
                 "httpOnly": bool(c.get("httpOnly")),
                 "secure": secure, "sameSite": same_site}
        if exp:
            entry["expires"] = float(exp)
        out.append(entry)
    return out


async def _launch_browser(p, prefer_headed=True):
    """Launch headed when possible (looks like a real user session, which
    stops Facebook device-checkpointing the login). Tries REAL Google Chrome
    first - it renders 'I\'m not a robot' / 2FA challenges properly and looks
    like the user\'s everyday device; falls back to bundled Chromium, then to
    headless only when there is genuinely no display."""
    if prefer_headed:
        try:
            return await p.chromium.launch(channel="chrome", headless=False,
                                           args=STEALTH_ARGS)
        except Exception as e:
            print(f"  Google Chrome not usable ({str(e)[:70]}) - trying bundled Chromium")
        try:
            return await p.chromium.launch(headless=False, args=STEALTH_ARGS)
        except Exception:
            pass   # no display (CI without xvfb) -> headless fallback
    return await p.chromium.launch(headless=True, args=STEALTH_ARGS)


async def _new_context(p, storage_state=None):
    """Fresh context with a full, consistent browser fingerprint + stealth."""
    browser = await _launch_browser(p, prefer_headed=True)
    ctx = await browser.new_context(
        user_agent=UA,
        viewport={"width": 1366, "height": 900},
        locale="en-US",
        timezone_id="Europe/London",
        extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
        storage_state=storage_state,
    )
    await ctx.add_init_script(STEALTH_INIT)
    return browser, ctx


def _dump_debug(page, status, url, title, cookie_names):
    """Write screenshot + HTML + a plain-text report so a failed check is
    diagnosable instead of a blind 'expired/invalid'."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        txt = (f"status: {status}\nfinal url: {url}\npage title: {title}\n"
               f"cookies present after load: {cookie_names}\n")
        (DEBUG_DIR / "verify.txt").write_text(txt, encoding="utf-8")
        return True
    except Exception:
        return False


async def _verify_once(debug=False):
    """Single verification pass. Returns 'ok' | 'checkpoint' | 'not_logged_in'
    | 'error'. 'error' means the BROWSER itself could not complete the check
    (launch/display/network) - it is NOT proof the session is dead, and must
    never be reported as "no active login"."""
    try:
        async with async_playwright() as p:
            browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
            page = await ctx.new_page()
            try:
                try:
                    await page.goto("https://www.facebook.com/",
                                    wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    print(f"  verify: page load failed: {str(e)[:120]}")
                    return "error"
                await dismiss_overlays(page)
                await page.wait_for_timeout(5000)
                url = page.url.lower()
                title = await page.title()
                cookies = {c["name"] for c in await ctx.cookies()}
                has_login = {"c_user", "xs"} <= cookies

                if any(bit in url for bit in CHALLENGE_URL_BITS):
                    status = "checkpoint"
                elif has_login:
                    status = "ok"
                else:
                    status = "not_logged_in"

                if debug or status != "ok":
                    _dump_debug(page, status, url, title, sorted(cookies))
                    try:
                        await page.screenshot(path=str(DEBUG_DIR / "verify.png"))
                        (DEBUG_DIR / "verify.html").write_text(
                            await page.content(), encoding="utf-8")
                    except Exception:
                        pass
                return status
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass
    except Exception as e:
        print(f"  verify: browser failed: {str(e)[:120]}")
        return "error"


async def verify_session_report(debug=False):
    """Report: 'ok' | 'checkpoint' | 'not_logged_in' | 'missing'.
    Runs ONE headed verification pass (headed = far less likely to trip
    Facebook's new-device detection than the old headless loop)."""
    if not STATE_FILE.exists():
        return "missing"
    if not state_has_login():
        return "not_logged_in"
    return await _verify_once(debug=debug)


async def verify_detailed():
    """CLI-facing detailed check with full diagnostics."""
    console.print(f"[dim]state file: {STATE_FILE}[/dim]")
    names = session_cookie_names()
    have = {"c_user", "xs"} & names
    console.print(f"cookies in state: {sorted(names) if names else '(none)'}")
    if not state_has_login():
        console.print("[red]No c_user/xs login cookies in fb_state.json.[/red]")
        return
    console.print("[dim]Checking facebook.com with a real (headed) browser...[/dim]")
    status = await verify_session_report(debug=True)
    if status == "ok":
        console.print("[green]✅ SESSION OK - login cookies survived a real page load.[/green]")
        console.print("[dim]   Cloud mode (GitHub Actions): copy this file\'s content into the[/dim]")
        console.print("[dim]   repo secret FB_STATE_JSON  (Windows: type fb_state.json prints it)[/dim]")
        console.print("[dim]   and set the secret ALLOW_FB_ON_GITHUB = true.[/dim]")
        console.print("[dim]   ⚠️ GitHub\'s IP is a NEW device to Facebook - it can still get[/dim]")
        console.print("[dim]   challenged there; PC mode is the safest. Re-run this verify after[/dim]")
        console.print("[dim]   any cookie refresh.[/dim]")
    elif status == "checkpoint":
        console.print("[yellow]⚠️ CHECKPOINT - Facebook wants verification on this session.[/yellow]")
        console.print(f"[yellow]   See {DEBUG_DIR}\\verify.png to see the exact page.[/yellow]")
    elif status == "error":
        console.print("[red]❌ CHECK FAILED - the browser itself could not complete the page load.[/red]")
        console.print("[red]   This is a machine/display/network problem on THIS computer, NOT a dead[/red]")
        console.print("[red]   Facebook session. Fix the browser/display first, then re-run.[/red]")
        return
    else:
        console.print("[red]❌ NOT LOGGED IN - Facebook cleared c_user/xs during the page load.[/red]")
        console.print(f"[red]   Debug artifacts: {DEBUG_DIR}\\ (verify.png / verify.html / verify.txt)[/red]")
        console.print("[yellow]   This almost always means one of:[/yellow]")
        console.print("[yellow]   1. The export wasn\'t made while the News Feed was fully loaded.[/yellow]")
        console.print("[yellow]   2. A 'Was this you?' / new-device alert is waiting in your real[/yellow]")
        console.print("[yellow]      browser - open facebook.com there, approve it, tick[/yellow]")
        console.print("[yellow]      'Save this browser', THEN export + import once.[/yellow]")
        console.print("[yellow]   3. Don\'t re-run this check in a loop - each run looks like a[/yellow]")
        console.print("[yellow]      new device and re-kills the session.[/yellow]")


def year_from_text(txt):
    if not txt: return None
    m = re.search(r"(19|20)\d{2}", txt)
    return int(m.group(0)) if m else None

def age_from_year(y):
    return datetime.now().year - y if y else None

def _consider_earlier(best, cand):
    if cand is None:
        return best
    if best is None or cand < best:
        return cand
    return best


def latest_post_ts(text, now=None):
    """Best-effort timestamp of the MOST RECENT visible post, as an AWARE
    datetime in Africa/Lagos, or None when nothing date-like is visible.

    Only the relative/absolute labels Facebook prints next to posts are
    used ("just now", "Yesterday", "5h", "3 days", "March 14",
    "November 3, 2026 at 14:32") - never arbitrary years scraped from the
    whole page text."""
    if not text:
        return None
    now = (now or datetime.now(LAGOS)).astimezone(LAGOS)
    best = None
    low = " " + text.lower() + " "
    if re.search(r"\bjust now\b", low):
        best = _consider_earlier(best, now)
    if re.search(r"\byesterday\b", low):
        best = _consider_earlier(best, now - timedelta(days=1))
    for m in re.finditer(r"\b(\d{1,2})\s*(?:h|hr|hrs|hours?)\b", low):
        h = int(m.group(1))
        if 0 < h <= 72:
            best = _consider_earlier(best, now - timedelta(hours=h))
    for m in re.finditer(r"\b(\d{1,3})\s*(d|days?|w|weeks?)\b", low):
        n = int(m.group(1))
        unit = m.group(2)
        days = n * 7 if unit.startswith("w") else n
        if 1 <= days <= 730:
            best = _consider_earlier(best, now - timedelta(days=days))
    for m in re.finditer(r"\b(january|february|march|april|may|june|july|august|"
                         r"september|october|november|december)\s+(\d{1,2})"
                         r"(?:\s*,?\s*(\d{4}))?(?:\s+at\s+(\d{1,2}):(\d{2}))?", low):
        mon = MONTH_INDEX.get(m.group(1))
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else now.year
        if not mon:
            continue
        try:
            hh = int(m.group(4) or 0)
            mm = int(m.group(5) or 0)
            d = datetime(year, mon, day, hh, mm, tzinfo=LAGOS)
            if d > now and not m.group(3):
                d = datetime(year - 1, mon, day, hh, mm, tzinfo=LAGOS)
            if d <= now:
                best = _consider_earlier(best, d)
        except ValueError:
            pass
    return best


def post_in_range(ts, start_date, end_date):
    """Inclusive selected-range test, Africa/Lagos boundaries:
    start_date <= post < day_after_end. `ts` = Unix seconds from data-utime.
    A post with no verified timestamp is NOT a verified match when a range
    is selected (spec: exclude unverified dates from verified matches)."""
    if start_date is None and end_date is None:
        return True
    if not ts:
        return False
    ts_lagos = datetime.fromtimestamp(ts, tz=LAGOS)
    if start_date is not None and \
            ts_lagos < datetime.combine(start_date, datetime.min.time(), tzinfo=LAGOS):
        return False
    if end_date is not None and \
            ts_lagos >= datetime.combine(end_date + timedelta(days=1),
                                         datetime.min.time(), tzinfo=LAGOS):
        return False
    return True


def last_post_days_ago(text):
    """Back-compat shim: whole days between the latest visible post and now."""
    ts = latest_post_ts(text)
    if ts is None:
        return None
    delta = datetime.now(LAGOS) - ts
    return max(0.0, delta.total_seconds() / 86400.0)


async def human_pause(a=1.5, b=4.0):
    await asyncio.sleep(random.uniform(a, b))

async def dismiss_overlays(page):
    for sel in CONSENT_BUTTONS:
        try:
            btn = page.locator(sel).first
            if await btn.is_visible(timeout=1500):
                await btn.click()
                await human_pause(1, 2)
        except Exception:
            pass


async def doctor():
    """One-shot health check of the saved session."""
    await verify_detailed()

async def login(cookies_file=None):
    """Two ways to get a session - see module docstring."""
    if cookies_file:
        return await login_from_cookies(cookies_file)

    async with async_playwright() as p:
        browser, ctx = await _new_context(p)
        page = await ctx.new_page()
        await page.goto("https://www.facebook.com/login",
                        wait_until="domcontentloaded", timeout=60000)
        console.print("[yellow]A Chrome window just opened (your real Chrome if installed).[/yellow]")
        console.print("[yellow]  1. Log in to Facebook IN THAT WINDOW.[/yellow]")
        console.print("[yellow]  2. If Facebook shows 'I\'m not a robot' / verification /[/yellow]")
        console.print("[yellow]     2FA, COMPLETE it in that same window - those challenges[/yellow]")
        console.print("[yellow]     usually do NOT render in an automated browser.[/yellow]")
        console.print("[yellow]  3. Wait until your News Feed (home page) is FULLY loaded,[/yellow]")
        console.print("[yellow]     then press ENTER here.[/yellow]")

        saved = False
        for attempt in range(3):
            input()
            cookies = await ctx.cookies()
            names = {c["name"] for c in cookies}
            if "c_user" in names and "xs" in names:
                saved = True
                break
            url = page.url
            if any(bit in url for bit in CHALLENGE_URL_BITS):
                console.print(f"[red]You\'re still on the verification page ({url[:70]}...)[/red]")
                console.print("[red]Finish it in the browser window - full News Feed first -[/red]")
                console.print("[red]then press ENTER again. ({}/3)[/red]".format(attempt + 1))
            else:
                console.print("[red]No login session detected yet (no c_user/xs cookies).[/red]")
                console.print("[red]Make sure you\'re fully logged in inside the window, then[/red]")
                console.print("[red]press ENTER again. ({}/3)[/red]".format(attempt + 1))
        if not saved:
            console.print("[red]No verified login after 3 attempts - nothing was saved.[/red]")
            console.print("[red]Tip: solve the verification in your normal browser and use:[/red]")
            console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
            await browser.close()
            return

        await page.goto("https://www.facebook.com/", wait_until="domcontentloaded",
                        timeout=60000)
        await page.wait_for_timeout(3000)
        names = {c["name"] for c in await ctx.cookies()}
        if {"c_user", "xs"} <= names:
            await ctx.storage_state(path=str(STATE_FILE))
            console.print("[green]Session verified (c_user + xs) - saved to fb_state.json[/green]")
        else:
            console.print("[yellow]Login cookies vanished after reload - Facebook likely[/yellow]")
            console.print("[yellow]still wants verification. Nothing saved; try again.[/yellow]")
        await browser.close()


async def login_from_cookies(path):
    """Import a Cookie-Editor export made in your normal browser WHILE the
    News Feed was fully loaded, then verify with a REAL browser once.

    IMPORTANT: run this ONCE per export. Re-running it in a loop makes
    Facebook see a new device on every attempt and kills the session -
    that loop is what produced 7 straight 'expired/invalid' results."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as e:
        console.print(f"[red]Couldn\'t read {path}: {e}[/red]")
        return
    if not isinstance(raw, list):
        console.print("[red]That doesn\'t look like a Cookie-Editor export (expected a JSON list).[/red]")
        return
    cookies = cookie_editor_to_playwright(raw)
    if not cookies:
        console.print("[red]No unexpired facebook.com cookies found in that file.[/red]")
        console.print("[red]Make sure you exported from the facebook.com tab while[/red]")
        console.print("[red]logged in, then try again.[/red]")
        return
    names = {c["name"] for c in cookies}
    if not {"c_user", "xs"} <= names:
        console.print("[yellow]Warning: the export has no c_user/xs login cookies -[/yellow]")
        console.print("[yellow]it probably wasn\'t exported while logged in. Continuing anyway.[/yellow]")
    STATE_FILE.write_text(json.dumps({"cookies": cookies, "origins": []}, indent=2),
                          encoding="utf-8")
    console.print(f"[green]Imported {len(cookies)} facebook.com cookies -> fb_state.json[/green]")
    console.print("[dim]Verifying with a real (headed) browser...[/dim]")
    status = await verify_session_report(debug=True)
    if status == "ok":
        console.print("[green]✅ Session works - the daemon can use it now.[/green]")
        console.print("[dim]   Don\'t re-run this command to 'test' it - each run looks like[/dim]")
        console.print("[dim]   a new device. If searches fail later, use `python fb_scraper.py verify`.[/dim]")
    elif status == "checkpoint":
        console.print("[yellow]⚠️ Facebook still wants verification on this session.[/yellow]")
        console.print(f"[yellow]   Look at {DEBUG_DIR}\\verify.png - that\'s the page Facebook served.[/yellow]")
        console.print("[yellow]   1. Open facebook.com in your NORMAL browser (same account)[/yellow]")
        console.print("[yellow]   2. Complete the 2FA/CAPTCHA there, approve any 'Was this you?'[/yellow]")
        console.print("[yellow]      alert and tick 'Save this browser'[/yellow]")
        console.print("[yellow]   3. Re-export the cookies ONCE and run this command ONCE more.[/yellow]")
        console.print("[yellow]   The imported fb_state.json was kept - don\'t delete it.[/yellow]")
    elif status == "missing":
        console.print("[red]State file wasn\'t written - check permissions.[/red]")
    else:
        console.print("[yellow]⚠️ Facebook cleared the login cookies during the page load.[/yellow]")
        console.print(f"[yellow]   Debug: {DEBUG_DIR}\\verify.png / verify.txt[/yellow]")
        console.print("[yellow]   The cookies were imported fine - Facebook rejected the login.[/yellow]")
        console.print("[yellow]   Usual causes, in order:[/yellow]")
        console.print("[yellow]   1. The export was made on a tab that wasn\'t the loaded News Feed[/yellow]")
        console.print("[yellow]      (e.g. a checkpoint/login screen). Re-export while the feed is up.[/yellow]")
        console.print("[yellow]   2. A device alert is pending in your real browser - approve it,[/yellow]")
        console.print("[yellow]      tick 'Save this browser', THEN re-export once.[/yellow]")
        console.print("[yellow]   3. The account itself is flagged (very common on brand-new[/yellow]")
        console.print("[yellow]      accounts) - warm it up by using it normally for a few days.[/yellow]")
        console.print("[yellow]   fb_state.json was kept; the daemon will refuse to scrape only[/yellow]")
        console.print("[yellow]   if the session is truly dead at search time.[/yellow]")


async def extract_profile(page, url, kind):
    """Visit a profile/page, then its About tab, and pull public fields."""
    rec = {"url": url, "type": kind, "name": None, "location": None,
           "about_location": None, "website": None, "email": None, "phone": None,
           "earliest_year": None, "inferred_age_years": None, "created": None,
           "last_post_date": None, "last_post_days_ago": None}
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await dismiss_overlays(page)
        await human_pause(2, 4)
        rec["name"] = (await page.title()).replace(" | Facebook", "").strip()

        ext = await page.eval_on_selector_all(
            'a[href^="http"]', "els => els.map(e => e.getAttribute('href'))")
        rec["website"] = next((h for h in ext if h and "facebook.com" not in h), None)

        body = await page.inner_text("body")

        post_ts = latest_post_ts(body)
        if post_ts is not None:
            ago = (datetime.now(LAGOS) - post_ts).total_seconds() / 86400.0
            rec["last_post_days_ago"] = round(ago, 1)
            rec["last_post_date"] = post_ts.strftime("%Y-%m-%d")
            rec["last_post_source"] = "visible post labels"

        await page.goto(url.rstrip("/") + "/about", wait_until="domcontentloaded", timeout=45000)
        await dismiss_overlays(page)
        await human_pause(1.5, 3.0)
        about = await page.inner_text("body")

        LABELS = {
            "location": r"^(Located in|Lives in|From|Address)$",
            "website": r"^Website$",
            "email": r"^Email$",
            "phone": r"^(Phone|Mobile|Contact)$",
            "joined": r"^Joined",
        }
        lines = [l.strip() for l in about.splitlines() if l.strip()]
        for i, line in enumerate(lines):
            for field, pat in LABELS.items():
                if re.match(pat, line, re.I) and i + 1 < len(lines):
                    if rec[field] is None or field == "location":
                        val = lines[i + 1][:160]
                        if field == "location":
                            rec["about_location"] = val
                            if rec["location"] is None:
                                rec["location"] = val
                        else:
                            rec[field] = val

        if kind == "pages":
            m = re.search(r"(?:Page created|Created)\D{0,10}([A-Z][a-z]+ \d{1,2}, (19|20)\d{2})",
                          body + "\n" + about)
            if m:
                rec["created"] = m.group(1)
                y = year_from_text(m.group(1))
                rec["earliest_year"] = y
                rec["inferred_age_years"] = age_from_year(y)
        else:
            # Account age must come from the REAL "Joined Facebook" date shown in
            # About - never from arbitrary years elsewhere on the page.
            joined_src = rec.get("joined") or ""
            y = None
            m = re.search(r"([A-Z][a-z]+)\s+(\d{1,2}),\s*((?:19|20)\d{2})", joined_src)
            if m and MONTH_INDEX.get(m.group(1).lower()):
                try:
                    mon = MONTH_INDEX[m.group(1).lower()]
                    y = int(m.group(3))
                    rec["joined_date"] = f"{y:04d}-{mon:02d}-{int(m.group(2)):02d}"
                except ValueError:
                    y = None
            if y is None:
                m = re.search(r"\b([A-Z][a-z]+)\s+((?:19|20)\d{2})\b", joined_src)
                if m and MONTH_INDEX.get(m.group(1).lower()):
                    mon = MONTH_INDEX[m.group(1).lower()]
                    y = int(m.group(2))
                    rec["joined_date"] = f"{y:04d}-{mon:02d}"
            if y:
                rec["earliest_year"] = y
                rec["inferred_age_years"] = age_from_year(y)
                rec["joined_source"] = "About: Joined Facebook"
            else:
                # Unknown stays unknown - it must never count as a verified match.
                rec["joined_source"] = "unknown"
    except Exception as e:
        rec["error"] = str(e)[:120]
    return rec


def extract_result_links(hrefs):
    links = set()
    for h in hrefs:
        if not h:
            continue
        base = h.split("?")[0].rstrip("/")
        m = re.match(r"^https://(?:www\.)?facebook\.com/([A-Za-z0-9._-]+)$", base)
        if not m:
            continue
        slug = m.group(1)
        if slug.lower() in EXCLUDED_SLUGS or slug.startswith("profile.php"):
            continue
        links.add(base)
    return links


# ------------------------------------------------------------------
# POSTS MODE (rewritten): inspect card CONTENT, expand "See more", open the
# post when needed, match keyword against text AND real href destinations
# (subdomain-aware), separate candidate-limit from result-limit, full diag.
# ------------------------------------------------------------------
POST_LINK_RES = [
    r"^https://(?:www\.)?facebook\.com/permalink\.php\?story_fbid=\d+",
    r"^https://(?:www\.)?facebook\.com/[A-Za-z0-9.]+/posts/(?:pfbid[A-Za-z0-9_-]+|\d+)",
    r"^https://(?:www\.)?facebook\.com/[A-Za-z0-9.]+/videos/(?:pfbid[A-Za-z0-9_-]+|\d+)",
    r"^https://(?:www\.)?facebook\.com/photo(?:\.php)?\?fbid=\d+",
    r"^https://(?:www\.)?facebook\.com/pfbid[A-Za-z0-9_-]+",
]
POST_LINK_SKIP = {"permalink.php", "photo.php", "watch", "login.php", "home.php"}


def is_post_link(h):
    h = (h or "").split("#")[0]
    return any(re.match(p, h) for p in POST_LINK_RES)


async def _expand_see_more(page):
    """Click every visible 'See more' control inside the main column (up to
    6 rounds). Counts found/expanded into DIAG. Never touches nav buttons -
    we scope to [role='main'] and match the exact label."""
    for _ in range(6):
        clicked = False
        try:
            btns = page.locator("[role='main'] >> text=/^See more$/i")
            n = await btns.count()
            if n:
                _diag_bump("see_more_found", n)
            for i in range(min(n, 4)):
                try:
                    if await btns.nth(i).is_visible(timeout=800):
                        await btns.nth(i).click(timeout=1500)
                        _diag_bump("see_more_expanded")
                        clicked = True
                        await page.wait_for_timeout(500)
                except Exception:
                    continue
        except Exception:
            pass
        if not clicked:
            break
    await human_pause(0.8, 1.6)


async def extract_post(page, url):
    """Visit one post permalink -> author, author URL, exact timestamp, FULL
    text (after 'See more' expansion), and the classified link buckets:
    post permalink / author profile / external links are never confused."""
    rec = {"url": url, "type": "post", "post": True, "name": None,
           "author": None, "author_url": None, "text": None,
           "timestamp": None, "date": None,
           "post_permalink": url, "external_links": []}
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await dismiss_overlays(page)
        await human_pause(1.8, 3.2)

        # 1) Expand truncated content BEFORE reading anything.
        await _expand_see_more(page)

        # 2) Read the real href destinations (not just visible text) - a post
        #    about something else that merely CONTAINS a Shopify store URL is
        #    relevant, even when the keyword never appears as plain text.
        hrefs = await page.eval_on_selector_all(
            "[role='main'] a[href]",
            "els => els.map(e => e.href)")
        hrefs = [h for h in (hrefs or []) if h]
        buckets = bucket_links(hrefs)

        # 3) Author: prefer a real profile link from the page over the URL slug.
        author_url = None
        for p in buckets["profile"]:
            slug = urlparse(p).path.strip("/").split("/")[0]
            if slug and slug.lower() not in POST_LINK_SKIP:
                author_url = p
                break
        if author_url is None:
            m = re.match(r"^https://(?:www\.)?facebook\.com/([A-Za-z0-9.]+)/", url)
            if m and m.group(1).lower() not in POST_LINK_SKIP:
                author_url = f"https://www.facebook.com/{m.group(1)}"
        if author_url:
            rec["author_url"] = author_url
            rec["author"] = urlparse(author_url).path.strip("/").split("/")[0]
            rec["name"] = rec["author"]

        # 4) Exact timestamp from data-utime.
        ts = None
        try:
            times = await page.eval_on_selector_all(
                "[data-utime]",
                "els => els.map(e => e.getAttribute('data-utime'))")
            for t in times or []:
                try:
                    v = int(t)
                    if v > 1_000_000_000:
                        ts = v
                        break
                except Exception:
                    continue
        except Exception:
            pass
        if ts is None:
            try:
                html_src = await page.content()
                m2 = re.search(r'data-utime="(\d{9,12})"', html_src)
                if m2:
                    ts = int(m2.group(1))
            except Exception:
                pass
        if ts:
            rec["timestamp"] = ts
            rec["date"] = datetime.fromtimestamp(ts, tz=LAGOS).strftime("%Y-%m-%d %H:%M")

        # 5) Full accessible text.
        try:
            body = await page.inner_text("[role='main']")
        except Exception:
            body = await page.inner_text("body")
        snippet = re.sub(r"\s+", " ", body or "").strip()
        rec["text"] = snippet[:2000]
        rec["all_hrefs"] = hrefs[:120]
        rec["external_links"] = buckets["external"][:20]
        rec["related_profiles"] = buckets["profile"][:10]
    except Exception as e:
        rec["error"] = str(e)[:120]
    return rec


async def scrape_posts(args, out):
    """Keyword POST search with TWO separate limits:
       --inspect-max  candidates to open and read (default 200)
       --max          qualifying results to return (default 20)
    Keeps inspecting candidates until the qualifying count is reached or the
    inspection limit / Facebook's result feed is exhausted."""
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    DIAG["mode"] = "posts"
    DIAG["keyword"] = args.query
    if not STATE_FILE.exists() or not state_has_login():
        console.print("[red]No active login session. Run:[/red]")
        console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
        return
    since = until = None
    if args.posted_since:
        try:
            since = datetime.strptime(args.posted_since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-since '{args.posted_since}' - YYYY-MM-DD.[/red]")
            return
    if args.posted_until:
        try:
            until = datetime.strptime(args.posted_until, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-until '{args.posted_until}' - YYYY-MM-DD.[/red]")
            return
    if args.active_within is not None:
        since_active = datetime.now() - timedelta(days=args.active_within)
        if since is None or since_active > since:
            since = since_active
    max_posts = min(max(int(args.max), 1), 60)
    inspect_max = min(max(int(args.inspect_max), max_posts), 500)
    DIAG["inspection_limit"] = inspect_max

    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()
        url = f"https://www.facebook.com/search/posts/?q={quote_plus(args.query)}"
        DIAG["search_url"] = url
        console.print(f"[cyan]Searching posts:[/cyan] {url}")
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await dismiss_overlays(page)
        await human_pause(3, 5)
        cookie_names = {c["name"] for c in await ctx.cookies()}
        cur = page.url.lower()
        if any(bit in cur for bit in CHALLENGE_URL_BITS) or not ({"c_user", "xs"} <= cookie_names):
            console.print("[red]Session rejected on the posts search page - re-login:[/red]")
            console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
            await page.screenshot(path=str(out / "debug_search.png"), full_page=True)
            await browser.close()
            return

        # ── Establish what the browser actually sees BEFORE extracting ──
        snap = await _page_snapshot(page)
        DIAG["final_url"] = snap["url"]
        DIAG["page_title"] = snap["title"]
        DIAG["body_sample"] = snap["body_sample"][:200]
        DIAG["restriction"] = snap["restricted"] or ""
        console.print(f"[dim]final url: {snap['url']}[/dim]")
        console.print(f"[dim]page title: {snap['title']}[/dim]")
        console.print(f"[dim]body sample: {snap['body_sample'][:120]}[/dim]")
        console.print(f"[dim]containers: {snap['containers']}  anchors: {snap['anchors']}"
                      + (f"  ⚠️ restriction: {snap['restricted']}" if snap["restricted"] else "") + "[/dim]")
        if snap["restricted"]:
            console.print(f"[red]Facebook served a restriction page ({snap['restricted']}) - extraction would be meaningless.[/red]")

        # ── Do not extract from a half-loaded page: give the result feed up
        #    to ~20s to render before the first scroll pass. ──
        for _wait in range(10):
            try:
                _n = await page.eval_on_selector_all(
                    "[role='main'] a[href]", "els => els.length")
            except Exception:
                _n = 0
            if _n > 3:
                break
            console.print(f"  waiting for results to load... ({_n} anchors so far)")
            await page.wait_for_timeout(2000)

        # ── Stage 1: collect candidate CARDS (post link + card text + card
        #    hrefs) by scrolling, until inspect_max candidates or the feed
        #    stops growing. Cards detected is a DIAGNOSTIC, not a limit. ──
        cards, seen = [], set()
        scrolls, stagnant = 0, 0
        while len(cards) < inspect_max and scrolls < 60 and stagnant < 4:
            try:
                found = await page.evaluate(
                    """() => {
                        const main = document.querySelector("[role='main']");
                        if (!main) return [];
                        const out = [];
                        const anchors = main.querySelectorAll("a[href]");
                        for (const a of anchors) {
                            const h = a.href || "";
                            if (!h) continue;
                            let card = a.closest("[role='article']") || a.parentElement;
                            for (let i = 0; i < 7 && card && card !== main; i++) {
                                if ((card.innerText || "").length > 120) break;
                                card = card.parentElement;
                            }
                            const text = card ? (card.innerText || "") : "";
                            const hrefs = card ? Array.from(card.querySelectorAll("a[href]")).map(x => x.href) : [];
                            out.push({href: h, text: text.slice(0, 3000), hrefs: hrefs.slice(0, 60)});
                        }
                        return out;
                    }""")
                added = 0
                for c in found or []:
                    h = c.get("href") or ""
                    if not is_post_link(h) or h in seen:
                        continue
                    seen.add(h)
                    cards.append({"post_link": h, "text": c.get("text", ""),
                                  "hrefs": c.get("hrefs", [])})
                    _diag_bump("anchors_extracted", len(c.get("hrefs") or []))
                    added += 1
                _diag_bump("result_cards_detected", added)
            except Exception:
                pass
            # Live counts of what the page actually contains right now.
            try:
                DIAG["result_containers"] = await page.eval_on_selector_all(
                    "[role='main'] [role='article']", "els => els.length")
                DIAG["anchors_total"] = await page.eval_on_selector_all(
                    "[role='main'] a[href]", "els => els.length")
            except Exception:
                pass
            console.print(f"  found {len(cards)} post candidates (scroll {scrolls + 1})"
                          f"  [containers: {DIAG.get('result_containers', 0)},"
                          f" anchors: {DIAG.get('anchors_total', 0)}]")
            # Keep a small sample of raw hrefs so a pattern mismatch is provable
            # from the diagnostics instead of guessable.
            try:
                _h = await page.eval_on_selector_all(
                    "[role='main'] a[href]", "els => els.slice(0, 25).map(e => e.href)")
                DIAG["sample_hrefs"] = [x for x in (_h or []) if x][:15]
            except Exception:
                pass
            before = len(cards)
            await page.mouse.wheel(0, 3200)
            await human_pause(2, 3.5)
            scrolls += 1
            stagnant = stagnant + 1 if len(cards) == before else 0
        if not cards:
            # Save what Facebook ACTUALLY served, then classify the failure.
            try:
                await page.screenshot(path=str(out / "debug_posts.png"), full_page=True)
                (out / "debug_posts.html").write_text(
                    await page.content(), encoding="utf-8")
            except Exception:
                pass
            snap = await _page_snapshot(page)
            DIAG["final_url"] = snap["url"]
            DIAG["page_title"] = snap["title"]
            DIAG["body_sample"] = snap["body_sample"][:200]
            DIAG["result_containers"] = snap["containers"]
            DIAG["anchors_total"] = snap["anchors"]
            DIAG["restriction"] = snap["restricted"] or DIAG.get("restriction", "")
            console.print("[yellow]0 post candidates found. Classifying why:[/yellow]")
            console.print(f"  final url: {snap['url']}")
            console.print(f"  page title: {snap['title']}")
            console.print(f"  body sample: {snap['body_sample'][:160]}")
            console.print(f"  visible result containers: {snap['containers']}"
                          f"  anchors: {snap['anchors']}")
            if snap["restricted"]:
                # Case 4 - Facebook restricted access (login wall / checkpoint / limit)
                console.print(f"[red]  -> CASE 4: Facebook restricted access"
                              f" ({snap['restricted']}). The search never ran.[/red]")
                DIAG["incomplete_reason"] = f"restricted:{snap['restricted']}"
            elif snap["containers"] == 0 and snap["anchors"] == 0:
                # Case 2 - the results region never loaded at all
                console.print("[red]  -> CASE 2: Facebook did NOT load results"
                              " (empty main region). Page saved to debug_posts.png/html.[/red]")
                DIAG["incomplete_reason"] = "results_not_loaded"
            elif snap["anchors"] > 0 and snap["containers"] == 0:
                # Case 3 - links exist but extraction can't see result containers
                console.print("[yellow]  -> CASE 3: extraction failure - anchors exist"
                              " but no [role='article'] containers; sample hrefs are in"
                              " _diag.sample_hrefs.[/yellow]")
                DIAG["incomplete_reason"] = "extraction_no_containers"
            elif snap["containers"] > 0:
                # Results loaded, links exist, but none matched post URL patterns
                console.print("[yellow]  -> between CASE 1 and 3: results loaded"
                              f" ({snap['containers']} containers) but no href matched"
                              " post URL patterns - sample hrefs in _diag.sample_hrefs.[/yellow]")
                DIAG["incomplete_reason"] = "extraction_no_post_link_match"
            else:
                # Case 1 - genuinely zero results for this keyword
                console.print("[yellow]  -> CASE 1: Facebook returned NO results for this"
                              " keyword. Try a broader query.[/yellow]")
                DIAG["incomplete_reason"] = "facebook_exposed_no_results"
            DIAG["search_incomplete"] = True
            DIAG["post_links_matched"] = 0
            _print_diag()
            console.print(f"[yellow]Saved: {out / 'debug_posts.png'} and {out / 'debug_posts.html'}[/yellow]")
            await browser.close()
            return

        DIAG["post_links_matched"] = len(cards)
        await browser.close()

        # ── Stage 2: inspect each candidate's CONTENT. Card-level keyword
        #    pre-match (incl. href destinations) first; the post is opened for
        #    full text + expansion + exact timestamp when the card can match. ──
        console.print(f"[green]Inspecting up to {inspect_max} candidates for '{args.query}'...[/green]")
        qualifying, inspected = [], 0
        s_date = since.date() if since is not None else None
        u_date = until.date() if until is not None else None

        async with async_playwright() as p:
            browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
            page = await ctx.new_page()
            for card in cards:
                if inspected >= inspect_max or len(qualifying) >= max_posts:
                    break
                # Card pre-match: keyword in card text, or in any card href
                # (destination URLs count - the keyword need NOT appear as
                # plain text). Domain keywords also match via subdomains.
                ev = match_evidence(card["text"], card["hrefs"], args.query)
                if ev is None:
                    _diag_bump("rejected_no_keyword_match")
                    continue   # card cannot match -> don't burn a page visit
                rec = await extract_post(page, card["post_link"])
                inspected += 1
                _diag_bump("candidates_inspected")
                console.print(f"  [{inspected}/{min(len(cards), inspect_max)}] {card['post_link'][:80]}")
                # Re-match on the FULL expanded post (text + real destinations).
                full_hrefs = (rec.get("all_hrefs") or []) + (rec.get("external_links") or [])
                full_ev = match_evidence(rec.get("text"), full_hrefs, args.query) or ev
                if full_ev is None:
                    _diag_bump("rejected_no_keyword_match")
                    continue
                if not post_in_range(rec.get("timestamp"), s_date, u_date):
                    _diag_bump("rejected_date")
                    continue
                rec["match_type"] = full_ev["type"]
                rec["match_evidence"] = full_ev["evidence"]
                _diag_bump("keyword_matches")
                qualifying.append(rec)
                await human_pause(1.5, 3.0)
            await browser.close()

        # ── Stage 3: dedupe, sort, honest reporting. ──
        seen_post_keys = set()
        uniq = []
        for r in qualifying:
            k = r.get("url") or f"{r.get('author')}|{r.get('timestamp')}"
            if k in seen_post_keys:
                continue
            seen_post_keys.add(k)
            uniq.append(r)
        uniq.sort(key=lambda r: (r.get("timestamp") or 0), reverse=True)

        DIAG["qualifying_results"] = len(uniq)
        DIAG["inspection_limit_reached"] = inspected >= inspect_max and len(uniq) < max_posts
        DIAG["search_incomplete"] = len(uniq) < max_posts
        if DIAG["search_incomplete"]:
            DIAG["incomplete_reason"] = (
                "inspection_limit_reached" if DIAG["inspection_limit_reached"]
                else "facebook_exposed_limited_candidates")

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        json_path = out / f"results_{stamp}.json"
        csv_path = out / f"results_{stamp}.csv"
        json_path.write_text(json.dumps({"results": uniq, "_diag": DIAG},
                                        indent=2, ensure_ascii=False), encoding="utf-8")
        fields = ["name", "author", "author_url", "url", "post_permalink", "date",
                  "timestamp", "text", "match_type", "match_evidence",
                  "external_links", "related_profiles", "error"]
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            for r in uniq:
                row = {k: r.get(k, "") for k in fields}
                row["external_links"] = " | ".join(r.get("external_links") or [])
                row["related_profiles"] = " | ".join(r.get("related_profiles") or [])
                w.writerow(row)
        console.print(f"\n[green]Kept {len(uniq)} qualifying posts after inspecting {inspected} candidates (limit {inspect_max}, wanted {max_posts}).[/green]")
        if len(uniq) < max_posts:
            console.print(f"[yellow]Search incomplete: {DIAG['incomplete_reason']} - inspected {inspected} candidates, only {len(uniq)} matched. Increase --inspect-max or broaden the keyword/date range.[/yellow]")
        _print_diag()
        console.print(f"Saved:\n  {json_path}\n  {csv_path}")


RESTRICT_PATTERNS = [
    ("checkpoint", r"checkpoint|two-step verification|confirm your identity|identity check"),
    ("login_wall", r"log in to continue|you must log in|login or sign up"),
    ("restricted", r"restricted|unusual activity|temporarily blocked|action blocked|you can't use this feature"),
    ("rate_limited", r"too many requests|try again later|please wait a few minutes"),
]


async def _page_snapshot(page):
    """Establish what the browser ACTUALLY sees on the search page:
    final URL, title, body sample, container/anchor counts, restriction
    indicators. Nothing here guesses - it reads the live DOM."""
    snap = {"url": page.url, "title": "", "body_sample": "", "body_len": 0,
            "containers": 0, "anchors": 0, "restricted": None}
    try:
        snap["title"] = await page.title()
    except Exception:
        pass
    try:
        body = await page.inner_text("body")
        snap["body_len"] = len(body or "")
        snap["body_sample"] = re.sub(r"\s+", " ", body or "")[:400]
    except Exception:
        pass
    try:
        snap["containers"] = await page.eval_on_selector_all(
            "[role='main'] [role='article']", "els => els.length")
    except Exception:
        pass
    try:
        snap["anchors"] = await page.eval_on_selector_all(
            "[role='main'] a[href]", "els => els.length")
    except Exception:
        pass
    low = ((snap["body_sample"] or "") + " " + (snap["url"] or "")).lower()
    for name, pat in RESTRICT_PATTERNS:
        if re.search(pat, low):
            snap["restricted"] = name
            break
    return snap


def _print_diag():
    """Print the diagnostics block to the console. Unicode-safe on Windows
    (uses _print_line - never crashes with UnicodeEncodeError)."""
    d = DIAG
    lines = [
        "──── search diagnostics ────",
        f"mode: {d['mode']}   keyword: {d['keyword']!r}",
        f"search url: {d['search_url']}",
        f"final page url: {d.get('final_url', '')}",
        f"page title: {d.get('page_title', '')}",
        f"page body sample: {d.get('body_sample', '')[:150]}",
        f"visible result containers: {d.get('result_containers', 0)}",
        f"anchors in main region: {d.get('anchors_total', 0)}",
        f"candidate post links matched: {d.get('post_links_matched', 0)}",
        f"restriction indicator: {d.get('restriction', '(none)')}",
        f"result cards detected: {d['result_cards_detected']}",
        f"candidates inspected: {d['candidates_inspected']} (limit {d['inspection_limit']})",
        f"anchors extracted: {d['anchors_extracted']}",
        f"urls -> post:{d['post_urls']} profile:{d['profile_urls']} page:{d['page_urls']} "
        f"group:{d['group_urls']} external:{d['external_urls']}",
        f"see more: found {d['see_more_found']} / expanded {d['see_more_expanded']}",
        f"keyword matches: {d['keyword_matches']}   no-match rejects: {d['rejected_no_keyword_match']}",
        f"rejected by filter -> date:{d['rejected_date']} country:{d['rejected_country']} "
        f"age:{d['rejected_age']} activity:{d['rejected_activity']}",
        f"qualifying results returned: {d['qualifying_results']}",
        f"inspection limit reached: {d['inspection_limit_reached']}",
        f"search incomplete: {d['search_incomplete']} ({d['incomplete_reason']})",
        "────────────────────────────",
    ]
    for ln in lines:
        _print_line("[dim]" + ln + "[/dim]")


async def scrape(args):
    """PEOPLE / PAGES mode (rewritten with content inspection):
    candidate result CARDS are read on the search page (text + every href),
    the keyword is matched against card CONTENT and embedded link
    destinations (not just the name), and only then is the profile visited
    for the country / age / activity filters. Two separate limits:
    --inspect-max candidates vs --max qualifying results."""
    if args.type == "posts":
        return await scrape_posts(args, Path(args.out))
    if not STATE_FILE.exists():
        console.print("[red]No session. Run: python fb_scraper.py login[/red]")
        console.print("[red]or import browser cookies:[/red]")
        console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
        return
    if not state_has_login():
        console.print("[red]fb_state.json has NO active login (missing c_user/xs cookies).[/red]")
        console.print("[red]It was probably saved mid-verification. Re-run:[/red]")
        console.print("[red]  python fb_scraper.py login[/red]")
        console.print("[red]or import cookies from your browser:[/red]")
        console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
        return

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    DIAG["mode"] = args.type
    DIAG["keyword"] = args.query
    max_results = min(max(int(args.max), 1), 60)
    inspect_max = min(max(int(args.inspect_max), max_results), 500)
    DIAG["inspection_limit"] = inspect_max

    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()

        search_type = "people" if args.type == "people" else "pages"
        q = args.query.replace(" ", "%20")
        url = f"https://www.facebook.com/search/{search_type}/?q={q}"
        DIAG["search_url"] = url

        console.print(f"[cyan]Searching:[/cyan] {url}")
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await dismiss_overlays(page)
        await human_pause(3, 5)

        title = await page.title()
        console.print(f"[dim]page title: {title}[/dim]")
        current_url = page.url.lower()

        cookie_names = {c["name"] for c in await ctx.cookies()}
        logged_in = {"c_user", "xs"} <= cookie_names
        if any(bit in current_url for bit in CHALLENGE_URL_BITS):
            console.print("[red]Facebook is asking for verification on this session[/red]")
            console.print("[red](checkpoint / 2FA / CAPTCHA). Open facebook.com in your[/red]")
            console.print("[red]normal browser, complete it there (tick 'Save this browser'),[/red]")
            console.print("[red]then re-export cookies and run:[/red]")
            console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
            console.print(f"[yellow]Debug saved to {out}\\debug_search.png[/yellow]")
            await page.screenshot(path=str(out / "debug_search.png"), full_page=True)
            await browser.close()
            return
        if not logged_in:
            console.print("[red]Not logged in! (Facebook cleared c_user/xs on the search page)[/red]")
            console.print("[red]The saved session is dead. Refresh it:[/red]")
            console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
            console.print(f"[yellow]Debug saved to {out}\\debug_search.png[/yellow]")
            await page.screenshot(path=str(out / "debug_search.png"), full_page=True)
            await browser.close()
            return
        try:
            await page.wait_for_selector('div[role="main"] a[href]', timeout=15000)
        except Exception:
            pass
        await human_pause(2, 4)

        # ── Stage 1: collect candidate CARDS: profile URL + the card's FULL
        #    text + every href in the card (public website link, About snippet,
        #    embedded post links all live here). ──
        card_map, scrolls, stagnant = {}, 0, 0
        while len(card_map) < inspect_max and scrolls < args.max_scrolls and stagnant < 4:
            try:
                rows = await page.evaluate(
                    """() => {
                        const main = document.querySelector("[role='main']");
                        if (!main) return [];
                        const out = [];
                        for (const a of main.querySelectorAll("a[href]")) {
                            const h = (a.href || "").split("?")[0].replace(/\/$/, "");
                            const m = h.match(/^https:\/\/(?:www\.)?facebook\.com\/([A-Za-z0-9._-]+)$/);
                            if (!m) continue;
                            if (["home","profile","bookmarks","saved","notifications","settings",
                                 "groups","events","marketplace","watch","gaming","pages","search",
                                 "help","login","recover","support","campaign","donate","fundraisers",
                                 "messages","friends","reels","stories","hashtag","policies","privacy",
                                 "places","jobs","ads","business","about","lite","mobile","logout",
                                 "confirm","checkpoint","two_step","error"].includes(m[1].toLowerCase()))
                                continue;
                            let card = a.closest("[role='article']") || a.parentElement;
                            for (let i = 0; i < 7 && card && card !== main; i++) {
                                if ((card.innerText || "").length > 120) break;
                                card = card.parentElement;
                            }
                            const text = card ? (card.innerText || "") : "";
                            const hrefs = card ? Array.from(card.querySelectorAll("a[href]")).map(x => x.href) : [];
                            out.push({href: h, text: text.slice(0, 3000), hrefs: hrefs.slice(0, 60)});
                        }
                        return out;
                    }""")
                added = 0
                for r in rows or []:
                    h = r.get("href")
                    if not h or h in card_map:
                        continue
                    card_map[h] = {"url": h, "text": r.get("text", ""),
                                   "hrefs": r.get("hrefs", [])}
                    _diag_bump("anchors_extracted", len(r.get("hrefs") or []))
                    added += 1
                _diag_bump("result_cards_detected", added)
            except Exception:
                pass
            console.print(f"  found {len(card_map)} candidate cards (scroll {scrolls + 1})")
            before = len(card_map)
            await page.mouse.wheel(0, 3000)
            await human_pause(2, 3.5)
            scrolls += 1
            stagnant = stagnant + 1 if len(card_map) == before else 0

        if not card_map:
            shot = out / "debug_search.png"
            html_path = out / "debug_search.html"
            await page.screenshot(path=str(shot), full_page=True)
            html_path.write_text(await page.content(), encoding="utf-8")
            console.print(f"[yellow]0 candidate cards found. Saved {shot} and {html_path}[/yellow]")
        await browser.close()

    # ── Stage 2: keyword-match on CARD CONTENT (name is NOT required) ──
    matched_cards = []
    for url, card in card_map.items():
        ev = match_evidence(card["text"], card["hrefs"], args.query)
        if ev:
            _diag_bump("keyword_matches")
            card["match_type"] = ev["type"]
            card["match_evidence"] = ev["evidence"]
            matched_cards.append(card)
        else:
            _diag_bump("rejected_no_keyword_match")
    console.print(f"[green]{len(matched_cards)} / {len(card_map)} candidates match '{args.query}' on card content (incl. link destinations).[/green]")
    if not matched_cards:
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "no_keyword_match_on_any_card"
        _print_diag()
        console.print("[yellow]0 matched. The keyword was not found in any result card's text or links.[/yellow]")
        return

    # ── Stage 3: visit matched profiles until qualifying count or limit ──
    since = until = None
    if args.posted_since:
        try:
            since = datetime.strptime(args.posted_since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-since date '{args.posted_since}' - use YYYY-MM-DD.[/red]")
            return
    if args.posted_until:
        try:
            until = datetime.strptime(args.posted_until, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-until date '{args.posted_until}' - use YYYY-MM-DD.[/red]")
            return
    if args.active_within is not None:
        since_active = datetime.now() - timedelta(days=args.active_within)
        if since is None or since_active > since:
            since = since_active

    hints = COUNTRY_NAMES.get(args.country.upper(), [args.country]) if args.country else []

    def ok(r):
        if hints:
            hay = (r.get("location") or "") + " " + (r.get("about_location") or "")
            if not any(h.lower() in hay.lower() for h in hints):
                _diag_bump("rejected_country")
                return False
        if args.min_age_years is not None:
            if r.get("inferred_age_years") is None:
                _diag_bump("rejected_age")
                return False
            if r["inferred_age_years"] < args.min_age_years:
                _diag_bump("rejected_age")
                return False
        ago = r.get("last_post_days_ago")
        if ago is not None and (since is not None or until is not None):
            post_date = (datetime.now() - timedelta(days=ago)).date()
            if since is not None and post_date < since.date():
                _diag_bump("rejected_activity")
                return False
            if until is not None and post_date > until.date():
                _diag_bump("rejected_activity")
                return False
        return True

    results, inspected = [], 0
    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()
        for card in matched_cards:
            if inspected >= inspect_max or len(results) >= max_results:
                break
            inspected += 1
            _diag_bump("candidates_inspected")
            console.print(f"  [{inspected}] {card['url']}  (match: {card['match_type']})")
            rec = await extract_profile(page, card["url"], args.type)
            rec["match_type"] = card["match_type"]
            rec["match_evidence"] = card["match_evidence"]
            if ok(rec):
                results.append(rec)
            await human_pause(1.5, 3.5)
        await browser.close()

    DIAG["qualifying_results"] = len(results)
    DIAG["inspection_limit_reached"] = inspected >= inspect_max and len(results) < max_results
    DIAG["search_incomplete"] = len(results) < max_results
    if DIAG["search_incomplete"]:
        DIAG["incomplete_reason"] = (
            "inspection_limit_reached" if DIAG["inspection_limit_reached"]
            else "no_more_matching_candidates")

    unknown_activity = sum(1 for r in results if r.get("last_post_days_ago") is None)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = out / f"results_{stamp}.json"
    csv_path = out / f"results_{stamp}.csv"
    json_path.write_text(json.dumps({"results": results, "_diag": DIAG},
                                    indent=2, ensure_ascii=False), encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "url", "type", "match_type",
                                          "match_evidence", "location", "about_location",
                                          "website", "email", "phone", "last_post_date",
                                          "last_post_days_ago", "earliest_year",
                                          "inferred_age_years", "created", "error"])
        w.writeheader()
        for r in results:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})

    if since is not None or until is not None:
        console.print(f"[dim]Activity window: posts since {since.date() if since else 'any time'}"
                      f" until {until.date() if until else 'today'}.[/dim]")
    console.print(f"\n[green]Kept {len(results)} / {inspected} inspected after filters (wanted {max_results}).[/green]")
    if len(results) < max_results:
        console.print(f"[yellow]Search incomplete: {DIAG['incomplete_reason']}. Increase --inspect-max or loosen filters.[/yellow]")
    if args.active_within is not None:
        console.print(f"[dim]{unknown_activity} kept with unknown activity (no dated posts visible).[/dim]")
    _print_diag()
    console.print(f"Saved:\n  {json_path}\n  {csv_path}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="check the saved Facebook session (run this first when things fail)")
    sub.add_parser("verify", help="detailed session check - writes fb_debug/verify.* on any problem")

    l = sub.add_parser("login", help="save your FB session (run once)")
    l.add_argument("--cookies", help="Cookie-Editor export (facebook.com) to import "
                                     "instead of logging in manually - use this when the "
                                     "verification/CAPTCHA page won't load in the automated window")

    s = sub.add_parser("scrape", help="run a search")
    s.add_argument("--query", required=True)
    s.add_argument("--type", choices=["people", "pages", "posts"], default="pages")
    s.add_argument("--country", help="ISO code e.g. GB, US, DE (filters by location text)")
    s.add_argument("--min-age-years", type=int, help="min inferred account age in years")
    s.add_argument("--active-within", type=int,
                   help="only keep profiles whose most recent visible post is within N days "
                        "(unknown activity is kept, tagged)")
    s.add_argument("--posted-since", help="only keep profiles whose most recent post is on/after "
                                          "this date, YYYY-MM-DD (unknown activity is kept, tagged)")
    s.add_argument("--posted-until", help="only keep profiles whose most recent post is on/before "
                                          "this date, YYYY-MM-DD (unknown activity is kept, tagged)")
    s.add_argument("--max", type=int, default=20, help="QUALIFYING results wanted (default 20)")
    s.add_argument("--inspect-max", type=int, default=200,
                   help="CANDIDATE result cards to inspect while searching (default 200; "
                        "the search continues until --max qualifying results are found, "
                        "this limit is reached, or Facebook stops exposing results)")
    s.add_argument("--max-scrolls", type=int, default=25)
    s.add_argument("--out", default="./results")
    s.add_argument("--headless", action="store_true", help="run browser invisibly (NOT recommended "
                                                           "- headless logins are what get sessions killed)")

    args = ap.parse_args()
    try:
        if args.cmd == "doctor":
            asyncio.run(doctor())
        elif args.cmd == "verify":
            asyncio.run(verify_detailed())
        elif args.cmd == "login":
            asyncio.run(login(cookies_file=args.cookies))
        elif args.cmd == "scrape":
            asyncio.run(scrape(args))
        else:
            ap.print_help()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user (Ctrl+C). Session files are safe.[/yellow]")


if __name__ == "__main__":
    main()
