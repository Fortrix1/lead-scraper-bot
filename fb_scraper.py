#!/usr/bin/env python3
"""
fb_scraper.py - local Facebook people/pages scraper with country, account-age
and recent-activity (last post) filters.

Usage:
  python fb_scraper.py login                     # log in manually (browser window)
  python fb_scraper.py login --cookies cookies.json
      # import a Cookie-Editor export from your NORMAL browser instead of
      # logging in manually. Best fix for the stuck two-step-verification /
      # CAPTCHA spinner: complete the verification in your real browser, export
      # the facebook.com cookies, feed them here.
  python fb_scraper.py verify                    # NEW: detailed session check
  python fb_scraper.py doctor                    # quick session health check
  python fb_scraper.py scrape --query "coffee shops" --type pages --country GB \
      --min-age-years 3 --active-within 30 --max 60 --out ./results
  python fb_scraper.py scrape --query "boutique owners" --type people \
      --posted-since 2026-10-01 --posted-until 2026-11-25 --max 40

Activity filters (all keep profiles whose posts can't be dated, tagged):
  --active-within N        most recent visible post within N days
  --posted-since DATE      most recent post on/after YYYY-MM-DD (with --active-within,
                           the stricter of the two wins)
  --posted-until DATE      most recent post on/before YYYY-MM-DD

FIXES vs the old version:
  * THE BIG ONE — verify_session_report() used to open a HEADLESS Chromium with
    a brand-new profile on every check. To Facebook that's a new device logging
    in with your cookies, every single time. On a new FB account that gets the
    session device-checkpointed and logged out almost immediately — which is
    exactly what your terminal log shows ("Session works" once, then
    "expired/invalid" forever after, 7 imports in a row).
    Verification now runs a REAL (headed) browser with a full fingerprint
    (viewport/locale/timezone/Accept-Language + webdriver flag removed), and
    falls back to headless only when there is no display at all (CI without
    xvfb). One verification ≠ one new suspicious device.
  * Verification is now DIAGNOSTIC: on any non-OK result it writes
    fb_debug/verify.png + verify.html + verify.txt (final URL, page title,
    which cookies survived) next to this file, so "doesn't work" becomes
    "here is the exact page Facebook served".
  * login_from_cookies keeps the imported state file even when verification
    fails, and tells you the two real causes (export not made on the loaded
    News Feed, or a "Was this you?" alert waiting in your real browser)
    instead of pushing you to re-import in a loop — re-importing repeatedly
    was itself killing the session faster.
"""
import argparse, asyncio, csv, json, random, re, sys, time
from urllib.parse import quote_plus
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from playwright.async_api import async_playwright
from rich.console import Console

console = Console()
# Anchored to THIS file's folder, never the caller's working directory —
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
# Session helpers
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
    first — it renders 'I'm not a robot' / 2FA challenges properly and looks
    like the user's everyday device; falls back to bundled Chromium, then to
    headless only when there is genuinely no display."""
    if prefer_headed:
        try:
            return await p.chromium.launch(channel="chrome", headless=False,
                                           args=STEALTH_ARGS)
        except Exception as e:
            print(f"  Google Chrome not usable ({str(e)[:70]}) — trying bundled Chromium")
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
        txt = (f"status: {status}\nfinal url: {page.url}\npage title: {title}\n"
               f"cookies present after load: {cookie_names}\n")
        (DEBUG_DIR / "verify.txt").write_text(txt, encoding="utf-8")
        # Screenshot/HTML are async — schedule them and don't crash on failure.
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
                    # Navigation failure (network/display/timeout) - the page
                    # never loaded, so no verdict about the session is possible.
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
        # Browser could not even launch (no display, missing Chromium...) -
        # say so instead of pretending Facebook rejected the login.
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
        console.print("[green]✅ SESSION OK — login cookies survived a real page load.[/green]")
        console.print("[dim]   Cloud mode (GitHub Actions): copy this file's content into the[/dim]")
        console.print("[dim]   repo secret FB_STATE_JSON  (Windows: type fb_state.json prints it)[/dim]")
        console.print("[dim]   and set the secret ALLOW_FB_ON_GITHUB = true.[/dim]")
        console.print("[dim]   ⚠️ GitHub's IP is a NEW device to Facebook — it can still get[/dim]")
        console.print("[dim]   challenged there; PC mode is the safest. Re-run this verify after[/dim]")
        console.print("[dim]   any cookie refresh.[/dim]")
    elif status == "checkpoint":
        console.print("[yellow]⚠️ CHECKPOINT — Facebook wants verification on this session.[/yellow]")
        console.print(f"[yellow]   See {DEBUG_DIR}\\verify.png to see the exact page.[/yellow]")
    elif status == "error":
        console.print("[red]❌ CHECK FAILED — the browser itself could not complete the page load.[/red]")
        console.print("[red]   This is a machine/display/network problem on THIS computer, NOT a dead[/red]")
        console.print("[red]   Facebook session. Fix the browser/display first, then re-run.[/red]")
        return
    else:
        console.print("[red]❌ NOT LOGGED IN — Facebook cleared c_user/xs during the page load.[/red]")
        console.print(f"[red]   Debug artifacts: {DEBUG_DIR}\\ (verify.png / verify.html / verify.txt)[/red]")
        console.print("[yellow]   This almost always means one of:[/yellow]")
        console.print("[yellow]   1. The export wasn't made while the News Feed was fully loaded.[/yellow]")
        console.print("[yellow]   2. A 'Was this you?' / new-device alert is waiting in your real[/yellow]")
        console.print("[yellow]      browser — open facebook.com there, approve it, tick[/yellow]")
        console.print("[yellow]      'Save this browser', THEN export + import once.[/yellow]")
        console.print("[yellow]   3. Don't re-run this check in a loop — each run looks like a[/yellow]")
        console.print("[yellow]      new device and re-kills the session.[/yellow]")


def year_from_text(txt):
    if not txt: return None
    m = re.search(r"(19|20)\d{2}", txt)
    return int(m.group(0)) if m else None

def age_from_year(y):
    return datetime.now().year - y if y else None

def _consider_earlier(best, cand):
    """Keep the smallest (most recent) candidate timestamp."""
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
    "November 3, 2026 at 14:32") — never arbitrary years scraped from the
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
    """Two ways to get a session — see module docstring."""
    if cookies_file:
        return await login_from_cookies(cookies_file)

    async with async_playwright() as p:
        browser, ctx = await _new_context(p)
        page = await ctx.new_page()
        await page.goto("https://www.facebook.com/login",
                        wait_until="domcontentloaded", timeout=60000)
        console.print("[yellow]A Chrome window just opened (your real Chrome if installed).[/yellow]")
        console.print("[yellow]  1. Log in to Facebook IN THAT WINDOW.[/yellow]")
        console.print("[yellow]  2. If Facebook shows 'I'm not a robot' / verification /[/yellow]")
        console.print("[yellow]     2FA, COMPLETE it in that same window — those challenges[/yellow]")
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
                console.print(f"[red]You're still on the verification page ({url[:70]}...)[/red]")
                console.print("[red]Finish it in the browser window — full News Feed first —[/red]")
                console.print("[red]then press ENTER again. ({}/3)[/red]".format(attempt + 1))
            else:
                console.print("[red]No login session detected yet (no c_user/xs cookies).[/red]")
                console.print("[red]Make sure you're fully logged in inside the window, then[/red]")
                console.print("[red]press ENTER again. ({}/3)[/red]".format(attempt + 1))
        if not saved:
            console.print("[red]No verified login after 3 attempts — nothing was saved.[/red]")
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
            console.print("[green]Session verified (c_user + xs) — saved to fb_state.json[/green]")
        else:
            console.print("[yellow]Login cookies vanished after reload — Facebook likely[/yellow]")
            console.print("[yellow]still wants verification. Nothing saved; try again.[/yellow]")
        await browser.close()


async def login_from_cookies(path):
    """Import a Cookie-Editor export made in your normal browser WHILE the
    News Feed was fully loaded, then verify with a REAL browser once.

    IMPORTANT: run this ONCE per export. Re-running it in a loop makes
    Facebook see a new device on every attempt and kills the session —
    that loop is what produced 7 straight 'expired/invalid' results."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception as e:
        console.print(f"[red]Couldn't read {path}: {e}[/red]")
        return
    if not isinstance(raw, list):
        console.print("[red]That doesn't look like a Cookie-Editor export (expected a JSON list).[/red]")
        return
    cookies = cookie_editor_to_playwright(raw)
    if not cookies:
        console.print("[red]No unexpired facebook.com cookies found in that file.[/red]")
        console.print("[red]Make sure you exported from the facebook.com tab while[/red]")
        console.print("[red]logged in, then try again.[/red]")
        return
    names = {c["name"] for c in cookies}
    if not {"c_user", "xs"} <= names:
        console.print("[yellow]Warning: the export has no c_user/xs login cookies —[/yellow]")
        console.print("[yellow]it probably wasn't exported while logged in. Continuing anyway.[/yellow]")
    STATE_FILE.write_text(json.dumps({"cookies": cookies, "origins": []}, indent=2),
                          encoding="utf-8")
    console.print(f"[green]Imported {len(cookies)} facebook.com cookies -> fb_state.json[/green]")
    console.print("[dim]Verifying with a real (headed) browser...[/dim]")
    status = await verify_session_report(debug=True)
    if status == "ok":
        console.print("[green]✅ Session works — the daemon can use it now.[/green]")
        console.print("[dim]   Don't re-run this command to 'test' it — each run looks like[/dim]")
        console.print("[dim]   a new device. If searches fail later, use `python fb_scraper.py verify`.[/dim]")
    elif status == "checkpoint":
        console.print("[yellow]⚠️ Facebook still wants verification on this session.[/yellow]")
        console.print(f"[yellow]   Look at {DEBUG_DIR}\\verify.png — that's the page Facebook served.[/yellow]")
        console.print("[yellow]   1. Open facebook.com in your NORMAL browser (same account)[/yellow]")
        console.print("[yellow]   2. Complete the 2FA/CAPTCHA there, approve any 'Was this you?'[/yellow]")
        console.print("[yellow]      alert and tick 'Save this browser'[/yellow]")
        console.print("[yellow]   3. Re-export the cookies ONCE and run this command ONCE more.[/yellow]")
        console.print("[yellow]   The imported fb_state.json was kept — don't delete it.[/yellow]")
    elif status == "missing":
        console.print("[red]State file wasn't written — check permissions.[/red]")
    else:
        console.print("[yellow]⚠️ Facebook cleared the login cookies during the page load.[/yellow]")
        console.print(f"[yellow]   Debug: {DEBUG_DIR}\\verify.png / verify.txt[/yellow]")
        console.print("[yellow]   The cookies were imported fine — Facebook rejected the login.[/yellow]")
        console.print("[yellow]   Usual causes, in order:[/yellow]")
        console.print("[yellow]   1. The export was made on a tab that wasn't the loaded News Feed[/yellow]")
        console.print("[yellow]      (e.g. a checkpoint/login screen). Re-export while the feed is up.[/yellow]")
        console.print("[yellow]   2. A device alert is pending in your real browser — approve it,[/yellow]")
        console.print("[yellow]      tick 'Save this browser', THEN re-export once.[/yellow]")
        console.print("[yellow]   3. The account itself is flagged (very common on brand-new[/yellow]")
        console.print("[yellow]      accounts) — warm it up by using it normally for a few days.[/yellow]")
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
            # About — never from arbitrary years elsewhere on the page.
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
                # Unknown stays unknown — it must never count as a verified match.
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

# ── NEW (v12): keyword POST search --------------------------------------------
# Facebook only shows post-search results to a LOGGED-IN account, so this runs
# through the saved session like the people/pages searches. It opens
# facebook.com/search/posts/?q=<keyword>, scrolls hard (defeating the lazy
# loading that hides older results — the same reason FB Lite shows you more),
# collects every post permalink, then visits each one and reads the exact
# Unix timestamp Facebook embeds in the page (data-utime) — so a "today"
# filter is exact to the second, better than FB Lite's day-granular filter.
# Honest limitation: Facebook decides how many results a search returns
# (sometimes 5, sometimes 50) — we collect everything visible and report
# exactly what was found.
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


async def extract_post(page, url):
    """Visit one post permalink -> author, exact timestamp, text snippet."""
    rec = {"url": url, "type": "post", "post": True, "name": None,
           "author": None, "author_url": None, "text": None,
           "timestamp": None, "date": None}
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await dismiss_overlays(page)
        await human_pause(1.8, 3.2)
        m = re.match(r"^https://(?:www\.)?facebook\.com/([A-Za-z0-9.]+)/", url)
        if m and m.group(1).lower() not in POST_LINK_SKIP:
            rec["author"] = m.group(1)
            rec["author_url"] = f"https://www.facebook.com/{m.group(1)}"
            rec["name"] = m.group(1)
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
                html = await page.content()
                m2 = re.search(r'data-utime="(\d{9,12})"', html)
                if m2:
                    ts = int(m2.group(1))
            except Exception:
                pass
        if ts:
            rec["timestamp"] = ts
            rec["date"] = datetime.fromtimestamp(ts, tz=LAGOS).strftime("%Y-%m-%d %H:%M")
        try:
            body = await page.inner_text("body")
            snippet = re.sub(r"\s+", " ", body or "").strip()
            rec["text"] = snippet[:350]
        except Exception:
            pass
    except Exception as e:
        rec["error"] = str(e)[:120]
    return rec


async def scrape_posts(args, out):
    """Keyword post search: --type posts --query "..." --posted-since/--posted-until
    (or --active-within N). Needs the saved login session like other searches."""
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    if not STATE_FILE.exists() or not state_has_login():
        console.print("[red]No active login session. Run:[/red]")
        console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
        return
    since = until = None
    if args.posted_since:
        try:
            since = datetime.strptime(args.posted_since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-since '{args.posted_since}' — YYYY-MM-DD.[/red]")
            return
    if args.posted_until:
        try:
            until = datetime.strptime(args.posted_until, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-until '{args.posted_until}' — YYYY-MM-DD.[/red]")
            return
    if args.active_within is not None:
        since_active = datetime.now() - timedelta(days=args.active_within)
        if since is None or since_active > since:
            since = since_active
    max_posts = min(max(int(args.max), 1), 60)

    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()
        url = f"https://www.facebook.com/search/posts/?q={quote_plus(args.query)}"
        console.print(f"[cyan]Searching posts:[/cyan] {url}")
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        await dismiss_overlays(page)
        await human_pause(3, 5)
        cookie_names = {c["name"] for c in await ctx.cookies()}
        cur = page.url.lower()
        if any(bit in cur for bit in CHALLENGE_URL_BITS) or not ({"c_user", "xs"} <= cookie_names):
            console.print("[red]Session rejected on the posts search page — re-login:[/red]")
            console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
            await page.screenshot(path=str(out / "debug_search.png"), full_page=True)
            await browser.close()
            return
        links, seen = [], set()
        scrolls = 0
        while len(links) < max_posts * 2 and scrolls < 45:
            try:
                hrefs = await page.eval_on_selector_all(
                    'div[role="main"] a[href]',
                    "els => els.map(e => e.href)")
                for h in hrefs or []:
                    if is_post_link(h) and h not in seen:
                        seen.add(h)
                        links.append(h)
            except Exception:
                pass
            console.print(f"  found {len(links)} post links (scroll {scrolls + 1})")
            await page.mouse.wheel(0, 3200)
            await human_pause(2, 3.5)
            scrolls += 1
        await browser.close()

    if not links:
        console.print(f"[yellow]0 post links found. Facebook decides how many results a search returns — try a broader keyword.[/yellow]")
        return

    console.print(f"[green]Visiting up to {max_posts} posts for exact dates...[/green]")
    results = []
    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()
        for i, link in enumerate(links[:max_posts], 1):
            console.print(f"  [{i}/{min(len(links), max_posts)}] {link[:80]}")
            results.append(await extract_post(page, link))
            await human_pause(1.5, 3.0)
        await browser.close()

    # De-duplicate by post URL first, then by (author, exact timestamp).
    seen_post_keys = set()
    uniq = []
    for r in results:
        k = r.get("url") or f"{r.get('author')}|{r.get('timestamp')}"
        if k in seen_post_keys:
            continue
        seen_post_keys.add(k)
        uniq.append(r)

    s_date = since.date() if since is not None else None
    u_date = until.date() if until is not None else None
    kept = [r for r in uniq if post_in_range(r.get("timestamp"), s_date, u_date)]
    kept.sort(key=lambda r: (r.get("timestamp") or 0), reverse=True)   # newest first

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = out / f"results_{stamp}.json"
    csv_path = out / f"results_{stamp}.csv"
    json_path.write_text(json.dumps(kept, indent=2, ensure_ascii=False), encoding="utf-8")
    fields = ["name", "url", "type", "author", "author_url", "text", "date",
              "timestamp", "location", "about_location", "website", "email",
              "phone", "last_post_date", "last_post_days_ago", "earliest_year",
              "inferred_age_years", "created", "error"]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in kept:
            w.writerow({k: r.get(k, "") for k in fields})
    console.print(f"\n[green]Kept {len(kept)} / {len(results)} posts after the date filter.[/green]")
    console.print(f"Saved:\n  {json_path}\n  {csv_path}")

async def scrape(args):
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

    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()

        search_type = "people" if args.type == "people" else "pages"
        q = args.query.replace(" ", "%20")
        url = f"https://www.facebook.com/search/{search_type}/?q={q}"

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

        links = set()
        scrolls = 0
        while len(links) < args.max and scrolls < args.max_scrolls:
            hrefs = await page.eval_on_selector_all(
                'div[role="main"] a[href]', "els => els.map(e => e.href)")
            links |= extract_result_links(hrefs)
            console.print(f"  found {len(links)} links (scroll {scrolls + 1})")
            await page.mouse.wheel(0, 3000)
            await human_pause(2, 3.5)
            scrolls += 1

        if not links:
            shot = out / "debug_search.png"
            html = out / "debug_search.html"
            await page.screenshot(path=str(shot), full_page=True)
            html.write_text(await page.content(), encoding="utf-8")
            console.print(f"[yellow]0 links found. Saved {shot} and {html}[/yellow]")
        await browser.close()

    links = list(links)[:args.max]
    console.print(f"[green]Collected {len(links)} candidates. Visiting each...[/green]")

    results = []
    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE))
        page = await ctx.new_page()
        for i, link in enumerate(links, 1):
            console.print(f"  [{i}/{len(links)}] {link}")
            rec = await extract_profile(page, link, args.type)
            results.append(rec)
            await human_pause(1.5, 3.5)
        await browser.close()

    since = until = None
    if args.posted_since:
        try:
            since = datetime.strptime(args.posted_since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-since date '{args.posted_since}' — use YYYY-MM-DD.[/red]")
            return
    if args.posted_until:
        try:
            until = datetime.strptime(args.posted_until, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-until date '{args.posted_until}' — use YYYY-MM-DD.[/red]")
            return
    if args.active_within is not None:
        since_active = datetime.now() - timedelta(days=args.active_within)
        if since is None or since_active > since:
            since = since_active

    hints = COUNTRY_NAMES.get(args.country.upper(), [args.country]) if args.country else []
    def ok(r):
        if hints:
            hay = (r.get("location") or "") + " " + (r.get("about_location") or "")
            if not any(h.lower() in hay.lower() for h in hints): return False
        if args.min_age_years is not None:
            if r.get("inferred_age_years") is None: return False
            if r["inferred_age_years"] < args.min_age_years: return False
        ago = r.get("last_post_days_ago")
        if ago is not None and (since is not None or until is not None):
            post_date = (datetime.now() - timedelta(days=ago)).date()
            if since is not None and post_date < since.date(): return False
            if until is not None and post_date > until.date(): return False
        return True

    kept = [r for r in results if ok(r)]
    unknown_activity = sum(1 for r in kept if r.get("last_post_days_ago") is None)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path = out / f"results_{stamp}.json"
    csv_path = out / f"results_{stamp}.csv"
    json_path.write_text(json.dumps(kept, indent=2, ensure_ascii=False), encoding="utf-8")
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "url", "type", "location", "about_location",
                                          "website", "email", "phone", "last_post_date",
                                          "last_post_days_ago", "earliest_year",
                                          "inferred_age_years", "created", "error"])
        w.writeheader()
        for r in kept:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})

    if since is not None or until is not None:
        console.print(f"[dim]Activity window: posts since {since.date() if since else 'any time'}"
                      f" until {until.date() if until else 'today'}.[/dim]")
    console.print(f"\n[green]Kept {len(kept)} / {len(results)} after filters.[/green]")
    if args.active_within is not None:
        console.print(f"[dim]{unknown_activity} kept with unknown activity (no dated posts visible).[/dim]")
    console.print(f"Saved:\n  {json_path}\n  {csv_path}")

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="check the saved Facebook session (run this first when things fail)")
    sub.add_parser("verify", help="detailed session check — writes fb_debug/verify.* on any problem")

    l = sub.add_parser("login", help="save your FB session (run once)")
    l.add_argument("--cookies", help="Cookie-Editor export (facebook.com) to import "
                                     "instead of logging in manually — use this when the "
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
    s.add_argument("--max", type=int, default=50, help="max candidates to visit")
    s.add_argument("--max-scrolls", type=int, default=15)
    s.add_argument("--out", default="./results")
    s.add_argument("--headless", action="store_true", help="run browser invisibly (NOT recommended "
                                                           "— headless logins are what get sessions killed)")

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