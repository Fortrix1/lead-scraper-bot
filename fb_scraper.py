#!/usr/bin/env python3
"""
fb_scraper.py - Facebook people/pages/posts scraper (v14 - content-inspecting,
search-page expansion, verified see-more, honest diagnostics + exit codes).

WHAT CHANGED IN THIS VERSION (read this first):
  1. POST CANDIDATE DISCOVERY REWRITTEN. The old code assumed every result
     lives in [role='article'] and that every post link matches one of a few
     strict URL shapes. Facebook often renders neither. The new collector
     walks EVERY anchor in the main column, climbs to a container (role=article
     when present, otherwise the smallest ancestor with real text), reads the
     card's full innerText and every href inside it, and accepts a card when
     ANY of its hrefs is a post-shaped link. Multiple URL shapes are accepted
     (permalink.php, /posts/, /videos/, /photos/, photo.php?fbid=, pfbid...).
  2. REAL "SEE MORE" EXPANSION, IN BOTH PLACES, WITH VERIFICATION:
       A. Search-results stage: after every couple of scroll passes, every
          visible "See more" control inside the main column is clicked (scoped
          to the column - never page chrome), then the column's text length
          is re-measured. A click only counts as an expansion when the text
          actually GREW. Repeats while text keeps growing (max rounds).
       B. Opened-post stage: the same verified expansion runs inside the
          post before anything is read. Controls found / clicked / failed /
          posts actually expanded / still truncated are tracked separately in
          DIAG.
  3. FULL POST + AUTHOR EXTRACTION:
       - Complete post text (50k cap, flagged if hit) - no 2000-char preview.
       - Author: the VISIBLE name on the post (h2/h3/h4/strong link text),
         never just the URL slug; the author's profile/Page URL is kept
         separate from the post permalink and verified not to be the post.
       - Publication date/time from data-utime + the human-readable label.
       - External links with their real href destinations AND anchor text.
  4. DOMAIN-AWARE KEYWORD MATCHING (fixed false positive):
       keyword "myshopify.com" matches danial.myshopify.com and any URL whose
       HOST ENDS WITH the keyword (true subdomain match only). It does NOT
       match myshopify.com.evil.com or notmyshopify.com - same characters in
       the middle are not a match. Plain-text keywords still get exact,
       keyword-in-url, and ~90% fuzzy (text-only) matching.
  5. SEPARATE LIMITS unchanged: --inspect-max candidates (default 200) vs
     --max qualifying results (default 20).
  6. DIAGNOSTICS + HONEST EXIT CODES:
       0 = search completed (including Facebook's genuine "no results" state)
       2 = search INCOMPLETE (results not loaded / extraction failure /
           restriction / inspection limit hit with fewer than requested)
       1 = crash
     The actual search page is screenshotted + saved as HTML at the point of
     failure, with final URL, title, body sample, container/anchor counts and
     a classified reason (results_not_loaded | extraction_no_containers |
     extraction_no_post_link_match | restricted:* | facebook_exposed_no_results
     | inspection_limit_reached | facebook_exposed_limited_candidates).
     fb_scraper_job.py reports partial results as PARTIAL instead of
     discarding them.
  7. WINDOWS-SAFE OUTPUT: stdout/stderr reconfigured with errors="replace",
     and every diagnostic line goes through _print_line() which can never
     raise UnicodeEncodeError.
  8. All JavaScript embedded in Python strings is raw (r"") so no invalid
     escape-sequence warnings are emitted.
"""
import argparse, asyncio, csv, json, random, re, sys, time
import html as htmlmod
from difflib import SequenceMatcher
from urllib.parse import quote_plus, urlparse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from playwright.async_api import async_playwright
from rich.console import Console

console = Console()

# ── Windows console safety (fixes UnicodeEncodeError 'charmap'/CP1252) ──
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(errors="replace")
        except Exception:
            pass


def _print_line(text):
    """Print one diagnostic line. Never raises UnicodeEncodeError."""
    try:
        console.print(text)
    except UnicodeEncodeError:
        plain = re.sub(r"\[/?[a-z]+\]", "", str(text))
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        try:
            print(plain.encode(enc, errors="replace").decode(enc, errors="replace"))
        except Exception:
            print(plain.encode("ascii", errors="backslashreplace").decode("ascii"))

STATE_FILE = Path(__file__).resolve().parent / "fb_state.json"
DEBUG_DIR = Path(__file__).resolve().parent / "fb_debug"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
STEALTH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
]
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

LAGOS = ZoneInfo("Africa/Lagos")

CHALLENGE_URL_BITS = ("checkpoint", "two_step_verification", "confirm", "challenge", "devices")

# Full-text cap for stored post text. Nothing smaller is ever silently used;
# when the cap is hit, text_truncated=True is recorded and reported.
TEXT_CAP = 50000
EXTERNAL_LINK_CAP = 60

# ------------------------------------------------------------------
# DIAGNOSTICS: one shared counters block per run.
# ------------------------------------------------------------------
DIAG = {
    "mode": "", "keyword": "", "search_url": "",
    "result_cards_detected": 0, "candidates_inspected": 0,
    "anchors_extracted": 0, "post_urls": 0, "profile_urls": 0,
    "page_urls": 0, "group_urls": 0, "external_urls": 0,
    "see_more_found": 0, "see_more_clicked": 0, "see_more_failed": 0,
    "see_more_expanded": 0, "posts_expanded": 0, "still_truncated": 0,
    "keyword_matches": 0, "rejected_no_keyword_match": 0,
    "rejected_date": 0, "rejected_country": 0,
    "rejected_age": 0, "rejected_activity": 0,
    "qualifying_results": 0,
    "inspection_limit": 0, "inspection_limit_reached": False,
    "search_incomplete": False, "incomplete_reason": "",
    "result_containers": 0, "anchors_total": 0,
    "final_url": "", "page_title": "", "body_sample": "", "restriction": "",
    "feed_exhausted": False, "end_of_results_detected": False,
    "permalink_unknown": 0, "card_only_records": 0,
    "author_found": 0, "date_found": 0,
    "search_complete_partial": False,
}


def _diag_bump(key, n=1):
    DIAG[key] = DIAG.get(key, 0) + n


# ------------------------------------------------------------------
# KEYWORD MATCHING: text, URL destinations, true subdomains, fuzzy text.
# ------------------------------------------------------------------
_DOMAINISH_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]*\.[a-z]{2,}$")


def keyword_is_domain(kw):
    k = (kw or "").strip().lower()
    return bool(_DOMAINISH_RE.match(k)) and " " not in k


def _host_matches_keyword(host, kw):
    """True ONLY for an exact host match or a true subdomain match.
    myshopify.com matches: myshopify.com, danial.myshopify.com.
    It does NOT match: notmyshopify.com, myshopify.com.evil.com."""
    host = (host or "").lower().split(":")[0]
    host = re.sub(r"^www\.", "", host)
    kw = re.sub(r"^www\.", "", (kw or "").strip().lower())
    if not host or not kw:
        return False
    return host == kw or host.endswith("." + kw)


def match_evidence(text, hrefs, keyword):
    """Why a candidate (card or post) matches the keyword, or None."""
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
        hl = h.lower()
        if kw_l in hl:
            return {"type": "keyword_in_url", "evidence": h}
        # Multi-word keywords also match URL slugs where Facebook/webmasters
        # use hyphens or underscores instead of spaces.
        if " " in kw_l and kw_l in re.sub(r"[-_/]+", " ", hl):
            return {"type": "keyword_in_url", "evidence": h}
    tokens = re.findall(r"[a-z0-9']{3,}", tl)
    for t in tokens:
        if abs(len(t) - len(kw_l)) <= 3 and \
                SequenceMatcher(None, t, kw_l).ratio() >= 0.90:
            return {"type": "fuzzy_text", "evidence": t}
    return None


# ------------------------------------------------------------------
# URL CLASSIFICATION: separate buckets, never one restrictive regex.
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
            or "/videos/" in path or "/photos/" in path \
            or re.search(r"/photo(\.php)?|/pfbid", path):
        return "post", u
    if "/groups/" in path:
        return "group", u
    if "/pages/" in path:
        return "page", u
    slug = path.strip("/").split("/")[0]
    if slug and slug not in EXCLUDED_SLUGS and not slug.endswith(".php"):
        return "profile", u
    return "fb_other", u


def bucket_links(hrefs):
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
    if prefer_headed:
        try:
            return await p.chromium.launch(channel="chrome", headless=False,
                                           args=STEALTH_ARGS)
        except Exception as e:
            print(f"  Google Chrome not usable ({str(e)[:70]}) - trying bundled Chromium")
        try:
            return await p.chromium.launch(headless=False, args=STEALTH_ARGS)
        except Exception:
            pass
    return await p.chromium.launch(headless=True, args=STEALTH_ARGS)


async def _new_context(p, storage_state=None, headless=False):
    browser = await _launch_browser(p, prefer_headed=not headless)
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
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        txt = (f"status: {status}\nfinal url: {url}\npage title: {title}\n"
               f"cookies present after load: {cookie_names}\n")
        (DEBUG_DIR / "verify.txt").write_text(txt, encoding="utf-8")
        return True
    except Exception:
        return False


async def _verify_once(debug=False):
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
    if not STATE_FILE.exists():
        return "missing"
    if not state_has_login():
        return "not_logged_in"
    return await _verify_once(debug=debug)


async def verify_detailed():
    console.print(f"[dim]state file: {STATE_FILE}[/dim]")
    names = session_cookie_names()
    console.print(f"cookies in state: {sorted(names) if names else '(none)'}")
    if not state_has_login():
        console.print("[red]No c_user/xs login cookies in fb_state.json.[/red]")
        return
    console.print("[dim]Checking facebook.com with a real (headed) browser...[/dim]")
    status = await verify_session_report(debug=True)
    if status == "ok":
        console.print("[green]SESSION OK - login cookies survived a real page load.[/green]")
    elif status == "checkpoint":
        console.print("[yellow]CHECKPOINT - Facebook wants verification on this session.[/yellow]")
        console.print(f"[yellow]   See {DEBUG_DIR}\\verify.png to see the exact page.[/yellow]")
    elif status == "error":
        console.print("[red]CHECK FAILED - the browser itself could not load the page.[/red]")
        console.print("[red]   Machine/display/network problem here, NOT a dead session.[/red]")
    else:
        console.print("[red]NOT LOGGED IN - Facebook cleared c_user/xs during the page load.[/red]")
        console.print(f"[red]   Debug artifacts: {DEBUG_DIR}\\[/red]")


def year_from_text(txt):
    if not txt:
        return None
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
    """Inclusive selected-range test, Africa/Lagos boundaries.
    A post with no verified timestamp is NOT a verified match when a range
    is selected."""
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
    await verify_detailed()


async def login(cookies_file=None):
    if cookies_file:
        return await login_from_cookies(cookies_file)

    async with async_playwright() as p:
        browser, ctx = await _new_context(p)
        page = await ctx.new_page()
        await page.goto("https://www.facebook.com/login",
                        wait_until="domcontentloaded", timeout=60000)
        console.print("[yellow]A Chrome window just opened (your real Chrome if installed).[/yellow]")
        console.print("[yellow]  1. Log in to Facebook IN THAT WINDOW.[/yellow]")
        console.print("[yellow]  2. Complete any 'I'm not a robot' / verification / 2FA IN that window.[/yellow]")
        console.print("[yellow]  3. Wait until your News Feed is FULLY loaded, then press ENTER here.[/yellow]")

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
                console.print(f"[red]Still on the verification page ({url[:70]}...)[/red]")
                console.print(f"[red]Finish it in the browser window, then press ENTER again. ({attempt + 1}/3)[/red]")
            else:
                console.print(f"[red]No login session detected yet. ({attempt + 1}/3)[/red]")
        if not saved:
            console.print("[red]No verified login after 3 attempts - nothing was saved.[/red]")
            console.print("[red]Tip: python fb_scraper.py login --cookies cookies.json[/red]")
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
            console.print("[yellow]Login cookies vanished after reload - nothing saved; try again.[/yellow]")
        await browser.close()


async def login_from_cookies(path):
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
        return
    STATE_FILE.write_text(json.dumps({"cookies": cookies, "origins": []}, indent=2),
                          encoding="utf-8")
    console.print(f"[green]Imported {len(cookies)} facebook.com cookies -> fb_state.json[/green]")
    status = await verify_session_report(debug=True)
    if status == "ok":
        console.print("[green]Session works - the daemon can use it now.[/green]")
    elif status == "checkpoint":
        console.print("[yellow]Facebook still wants verification on this session.[/yellow]")
    else:
        console.print("[yellow]Facebook cleared the login cookies during the page load.[/yellow]")


async def extract_profile(page, url, kind):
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
                rec["joined_source"] = "unknown"
    except Exception as e:
        rec["error"] = str(e)[:120]
    return rec


# ------------------------------------------------------------------
# POSTS MODE
# ------------------------------------------------------------------
# Post-shaped URLs. ANY of these marks a post link; they are used together
# with the in-page collector so a markup change in one place doesn't kill
# discovery.
POST_LINK_RES = [
    r"permalink\.php\?[^#]*story_fbid=\d+",
    r"/posts/(?:pfbid[\w-]+|\d+)(?:[/?#]|$)",
    r"/videos/(?:pfbid[\w-]+|\d+)(?:[/?#]|$)",
    r"/photos/(?:pfbid[\w-]+|[^\s?#]+)(?:[/?#]|$)",
    r"/photo(?:\.php)?\?[^#]*fbid=\d+",
    r"facebook\.com/pfbid[\w-]+",
]
POST_LINK_SKIP = {"permalink.php", "photo.php", "watch", "login.php", "home.php"}


def is_post_link(h):
    h = (h or "").split("#")[0]
    if not h:
        return False
    if "facebook.com" not in h and not h.startswith("/"):
        return False
    return any(re.search(p, h) for p in POST_LINK_RES)


# JavaScript: collect result cards from the LIVE search page. Every anchor in
# the main column is examined; each card contributes its full visible text and
# every href inside it. A card qualifies when any href is post-shaped.
CARD_COLLECT_JS = r"""() => {
    const main = document.querySelector("[role='main']") || document.body;
    const out = [];
    const seenCards = new Set();
    const postish = (h) => {
        if (!h) return false;
        return /permalink\.php\?[^#]*story_fbid=\d+/.test(h)
            || /\/posts\/(pfbid[\w-]+|\d+)(?:[/?#]|$)/.test(h)
            || /\/videos\/(pfbid[\w-]+|\d+)(?:[/?#]|$)/.test(h)
            || /\/photos\/(pfbid[\w-]+|[^\s?#]+)(?:[/?#]|$)/.test(h)
            || /\/photo(?:\.php)?\?[^#]*fbid=\d+/.test(h)
            || /facebook\.com\/pfbid[\w-]+/.test(h);
    };
    const anchors = Array.from(main.querySelectorAll("a[href]"));
    for (const a of anchors) {
        let card = a.closest("[role='article']");
        if (!card) {
            card = a.parentElement;
            for (let i = 0; i < 8 && card && card !== main; i++) {
                if ((card.innerText || "").length > 120) break;
                card = card.parentElement;
            }
        }
        if (!card || card === main || seenCards.has(card)) continue;
        seenCards.add(card);
        const hrefs = Array.from(card.querySelectorAll("a[href]"))
                           .map(x => x.href).slice(0, 100);
        const post = hrefs.find(postish) || (postish(a.href) ? a.href : null);
        out.push({text: (card.innerText || "").slice(0, 8000),
                  hrefs: hrefs, post: post});
    }
    return out;
}"""

# JavaScript: author name + profile URL from the OPENED post. Prefers the
# visible name (heading/strong link text) over the URL slug, and never
# returns the post URL itself as the author link.
AUTHOR_JS = r"""() => {
    const main = document.querySelector("[role='main']");
    const art = main ? (main.querySelector("[role='article']") || main) : document;
    const skip = new Set(["permalink.php","photo.php","watch","login.php",
                          "home.php","profile.php","watch"]);
    const pick = (a) => {
        if (!a) return null;
        const h = a.getAttribute("href") || "";
        if (!h || h.startsWith("#") || h.startsWith("javascript:")) return null;
        let u;
        try { u = new URL(h, location.href); } catch (e) { return null; }
        if (!/(^|\.)facebook\.com$/.test(u.hostname) && !u.hostname.endsWith(".fb.com")) return null;
        const path = u.pathname.replace(/\/+$/, "");
        if (!/^\/[A-Za-z0-9.]/.test(path)) return null;
        const slug = (path.split("/")[1] || "").toLowerCase();
        if (!slug || skip.has(slug)) return null;
        if (path.includes("/posts/") || path.includes("/videos/") ||
            path.includes("/photos/") || path.includes("/permalink.php")) return null;
        const name = (a.innerText || "").trim().split("\n")[0].trim().slice(0, 120);
        return {url: u.origin + path, name: name || slug};
    };
    for (const sel of ["h2 a[href]", "h3 a[href]", "h4 a[href]", "strong a[href]"]) {
        const r = pick(art.querySelector(sel));
        if (r) return r;
    }
    for (const a of art.querySelectorAll("a[href]")) {
        const r = pick(a);
        if (r) return r;
    }
    return {url: null, name: null};
}"""

SEE_MORE_SEL = "text=/^see more$/i"


async def _read_main_text_len(page, scope="[role='main']"):
    try:
        root = page.locator(scope).first
        if await root.count() == 0:
            return 0
        txt = await root.inner_text()
        return len(txt or "")
    except Exception:
        return 0


# ------------------------------------------------------------------
# POSTS REPORTING — full JSON / TXT / HTML. The complete data (full text,
# every link, author, permalink, dates, match reason, warnings) is kept
# in ALL three formats; nothing is silently discarded.
# ------------------------------------------------------------------
REPORT_LINK_CAP = 200

END_OF_RESULTS_PAT = re.compile(
    r"no more results|end of results|try different keywords|"
    r"we couldn't find anything|no results found", re.I)


def _esc(s):
    return htmlmod.escape(str(s if s is not None else ""))


def write_post_reports(uniq, diag, out, stamp):
    """Write full JSON + TXT + HTML reports for the posts search.
    Returns (json_path, txt_path, html_path)."""
    out = Path(out)
    json_path = out / f"results_{stamp}.json"
    txt_path = out / f"results_{stamp}.txt"
    html_path = out / f"results_{stamp}.html"

    # ---- JSON: complete structured data ----
    json_path.write_text(json.dumps({"results": uniq, "_diag": diag},
                                    indent=2, ensure_ascii=False), encoding="utf-8")

    # ---- TXT: one consolidated, complete list ----
    lines = []
    status_word = ("INCOMPLETE - " + str(diag.get("incomplete_reason", ""))) \
        if diag.get("search_incomplete") else \
        ("complete (feed exhausted - fewer than requested)"
         if diag.get("search_complete_partial") else "complete")
    lines.append("=" * 72)
    lines.append(f"FACEBOOK POSTS SEARCH - keyword: {diag.get('keyword', '')!r}")
    lines.append(f"search url: {diag.get('search_url', '')}")
    lines.append(f"status: {status_word}")
    lines.append(f"generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    lines.append(f"candidates inspected: {diag.get('candidates_inspected', 0)}"
                 f" (limit {diag.get('inspection_limit', 0)})"
                 f"   qualifying results: {len(uniq)}")
    lines.append("=" * 72)
    for i, r in enumerate(uniq, 1):
        lines.append("")
        lines.append(f"--- RESULT {i} ---")
        lines.append(f"author:      {r.get('author') or '(unknown)'}")
        if r.get("author_url"):
            lines.append(f"author url:  {r['author_url']}")
        lines.append(f"posted:      {r.get('date') or 'unknown'}"
                     + (f"  (label: {r.get('date_label')})" if r.get("date_label") else ""))
        lines.append(f"permalink:   {r.get('post_permalink') or '(no permalink on card)'}")
        lines.append(f"match:       {r.get('match_type')} -> {r.get('match_evidence')}")
        lines.append(f"date filter: {r.get('date_filter_status', 'n/a')}")
        for w in r.get("warnings", []):
            lines.append(f"WARNING:     {w}")
        ext = r.get("external_links") or []
        if ext:
            lines.append(f"external links ({len(ext)}):")
            for l in ext[:REPORT_LINK_CAP]:
                label = (" [" + l.get("text") + "]") if l.get("text") else ""
                lines.append(f"  - {l.get('url')}{label}")
        lines.append("full text:")
        lines.append(r.get("text") or "(no text captured)")
    txt_path.write_text("\n".join(lines), encoding="utf-8")

    # ---- HTML: clickable, clearly separated posts ----
    cards = []
    for i, r in enumerate(uniq, 1):
        permalink = r.get("post_permalink") or ""
        author_url = r.get("author_url") or ""
        author_html = (f'<a href="{_esc(author_url)}">{_esc(r.get("author"))}</a>'
                       if author_url else _esc(r.get("author") or "(unknown author)"))
        ext_html = "".join(
            f'<li><a href="{_esc(l.get("url", ""))}">{_esc(l.get("url", ""))}</a>'
            + (f' <span class="lt">{_esc(l.get("text", ""))}</span>' if l.get("text") else "")
            + "</li>"
            for l in (r.get("external_links") or [])[:REPORT_LINK_CAP])
        warn_html = "".join(f'<div class="warn">&#9888; {_esc(w)}</div>'
                            for w in r.get("warnings", []))
        text_html = _esc(r.get("text") or "").replace("\n", "<br>")
        cards.append(
            f'<article><h2>#{i} &mdash; {author_html}</h2>'
            f'<div class="meta">&#128197; posted: {_esc(r.get("date") or "unknown")}'
            + (f' &middot; <a href="{_esc(permalink)}">post permalink &#8599;</a>' if permalink else "")
            + f'<br>&#127919; match: {_esc(str(r.get("match_type", "")))}'
              f' &rarr; {_esc(str(r.get("match_evidence", ""))[:200])}'
            + f'<br>&#128197; date filter: {_esc(str(r.get("date_filter_status", "n/a")))}'
            + warn_html
            + f'</div><div class="txt">{text_html}</div>'
            + (f'<h3>External links</h3><ul>{ext_html}</ul>' if ext_html else "")
            + "</article>")
    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>FB posts - {_esc(diag.get('keyword', ''))}</title>"
        "<style>body{font:15px/1.55 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;"
        "background:#0b1220;color:#e6edf7;margin:0;padding:28px 14px 60px}"
        "main{max-width:860px;margin:auto;display:grid;gap:18px}"
        "article{background:#111c33;border:1px solid #1f2c4d;border-radius:14px;padding:20px}"
        "h1{font-size:20px}h2{font-size:16px;margin:0 0 8px}a{color:#38bdf8}"
        ".meta{color:#8ea0bf;font-size:13px;margin-bottom:10px}"
        ".warn{color:#fbbf24;font-size:13px;margin-top:4px}"
        ".lt{color:#8ea0bf;font-size:12px}"
        "ul{margin:6px 0 0;padding-left:20px}</style></head><body><main>"
        f"<h1>&#128221; Facebook posts - {_esc(diag.get('keyword', ''))}</h1>"
        f"<p class='meta'>{len(uniq)} result(s) &middot; {_esc(status_word)}"
        f" &middot; generated {datetime.now().strftime('%Y-%m-%d %H:%M')}</p>"
        + "".join(cards) + "</main></body></html>")
    html_path.write_text(page, encoding="utf-8")
    return json_path, txt_path, html_path


async def _expand_see_more(page, scope="[role='main']", max_rounds=5):
    """Click the REAL "See more" controls inside `scope` ONLY (never page
    chrome), VERIFY each expansion by measuring text growth, and repeat while
    the text keeps growing. Returns a per-call stats dict; a click only
    counts as expanded when the before/after text length actually grew."""
    stats = {"found": 0, "clicked": 0, "failed": 0, "expanded": 0}
    prev_len = await _read_main_text_len(page, scope)
    for _ in range(max_rounds):
        try:
            controls = page.locator(f"{scope} >> {SEE_MORE_SEL}")
            n = await controls.count()
        except Exception:
            break
        if n == 0:
            break
        stats["found"] += n
        clicked = False
        for i in range(min(n, 10)):
            try:
                c = controls.nth(i)
                if not await c.is_visible(timeout=600):
                    continue
                await c.click(timeout=1500)
                stats["clicked"] += 1
                clicked = True
                await page.wait_for_timeout(400)
            except Exception:
                stats["failed"] += 1
        if not clicked:
            break
        await page.wait_for_timeout(800)
        new_len = await _read_main_text_len(page, scope)
        if new_len > prev_len:
            stats["expanded"] += 1
            prev_len = new_len
    try:
        remaining = await page.locator(f"{scope} >> {SEE_MORE_SEL}").count()
        stats["still_truncated"] = remaining > 0
    except Exception:
        stats["still_truncated"] = False
    return stats


def _bump_see_more(stats):
    for k in ("found", "clicked", "failed", "expanded"):
        _diag_bump("see_more_" + k, stats.get(k, 0))
    if stats.get("still_truncated"):
        _diag_bump("still_truncated")


def _date_filter_status(ts, s_date, u_date):
    if s_date is None and u_date is None:
        return "no_range"
    if not ts:
        return "unknown_date_kept"
    return "within_range" if post_in_range(ts, s_date, u_date) else "outside_range"


async def extract_post(page, url):
    """Open ONE verified post permalink -> full expanded text, visible
    author name + separate profile URL, exact timestamp, external links with
    real destinations + anchor text. "See more" is expanded INSIDE the post
    with before/after verification BEFORE anything is read."""
    rec = {"url": url, "type": "post", "post": True, "name": None,
           "author": None, "author_url": None, "text": None,
           "text_truncated": False, "timestamp": None, "date": None,
           "date_label": None, "post_permalink": url, "external_links": [],
           "external_links_truncated": False, "warnings": [],
           "see_more": {"found": 0, "clicked": 0, "failed": 0,
                        "expanded": 0, "still_truncated": False}}
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await dismiss_overlays(page)
        await human_pause(1.8, 3.2)

        # 1) Expand truncated content INSIDE this post before reading.
        st = await _expand_see_more(page, scope="[role='main']")
        rec["see_more"] = st
        _bump_see_more(st)
        if st.get("expanded"):
            _diag_bump("posts_expanded")
        if st.get("still_truncated"):
            rec["warnings"].append("a 'See more' control remains - post may still be truncated")

        # 2) Author: visible name + profile URL, kept separate from the
        #    post permalink and never the post URL itself.
        try:
            author = await page.evaluate(AUTHOR_JS)
            if author:
                if author.get("url"):
                    rec["author_url"] = author["url"]
                if author.get("name"):
                    rec["author"] = author["name"]
                    rec["name"] = author["name"]
        except Exception:
            pass
        if rec["author_url"] is None:
            m = re.match(r"^https://(?:www\.)?facebook\.com/([A-Za-z0-9.]+)/", url)
            if m and m.group(1).lower() not in POST_LINK_SKIP:
                rec["author_url"] = f"https://www.facebook.com/{m.group(1)}"
                if rec["author"] is None:
                    rec["author"] = m.group(1)
                    rec["name"] = m.group(1)
                    rec["warnings"].append("author name taken from URL slug - visible name not found")
        if rec["author"] and rec["author_url"]:
            _diag_bump("author_found")

        # 3) Read href + anchor-text pairs from the main column.
        pairs = await page.eval_on_selector_all(
            "[role='main'] a[href]",
            "els => els.map(e => ({href: e.href, text: (e.innerText || '').trim().slice(0, 200)}))")
        hrefs = [p.get("href") for p in (pairs or []) if p.get("href")]
        buckets = bucket_links(hrefs)

        # 4) Exact timestamp from data-utime + its human label.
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
            _diag_bump("date_found")
            try:
                labels = await page.eval_on_selector_all(
                    "[data-utime]",
                    "els => els.map(e => (e.textContent || '').trim())")
                for lab in labels or []:
                    if lab:
                        rec["date_label"] = lab[:80]
                        break
            except Exception:
                pass
        else:
            rec["warnings"].append("publication date unknown - no data-utime found")

        # 5) FULL text (large cap, flagged when hit - never a silent preview).
        try:
            body = await page.inner_text("[role='main']")
        except Exception:
            body = await page.inner_text("body")
        body = re.sub(r"[ \t]+", " ", body or "").strip()
        if len(body) > TEXT_CAP:
            rec["text"] = body[:TEXT_CAP]
            rec["text_truncated"] = True
            rec["warnings"].append(f"post text capped at {TEXT_CAP} chars")
        else:
            rec["text"] = body
        rec["all_hrefs"] = hrefs[:150]

        # 6) External links with anchor text + real destinations.
        ext = []
        ext_seen = set()
        pair_by_href = {p.get("href"): p.get("text", "") for p in (pairs or [])}
        for l in buckets["external"]:
            if l in ext_seen:
                continue
            ext_seen.add(l)
            ext.append({"url": l, "text": pair_by_href.get(l, "")})
            if len(ext) >= EXTERNAL_LINK_CAP:
                rec["external_links_truncated"] = len(buckets["external"]) > EXTERNAL_LINK_CAP
                rec["warnings"].append("external link list capped")
                break
        rec["external_links"] = ext
        rec["related_profiles"] = buckets["profile"][:10]
    except Exception as e:
        rec["error"] = str(e)[:120]
        rec["warnings"].append("extraction error: " + str(e)[:100])
    return rec


def _card_record(card, ev):
    """A card WITHOUT a post permalink is still a real search result: keep
    its card-level data (never open an arbitrary link to 'complete' it)."""
    ts = card.get("ts")
    return {"url": None, "type": "post", "post": True,
            "name": card.get("author_name"),
            "author": card.get("author_name"),
            "author_url": card.get("author_url"),
            "text": card.get("text", "")[:TEXT_CAP],
            "text_truncated": len(card.get("text", "")) > TEXT_CAP,
            "timestamp": ts,
            "date": datetime.fromtimestamp(ts, tz=LAGOS).strftime("%Y-%m-%d %H:%M") if ts else None,
            "date_label": card.get("ts_label"),
            "post_permalink": None,
            "external_links": [], "external_links_truncated": False,
            "warnings": ["no post permalink on the card - card-level data only, not opened"],
            "see_more": {"found": 0, "clicked": 0, "failed": 0, "expanded": 0, "still_truncated": False},
            "match_type": ev["type"], "match_evidence": ev["evidence"],
            "card_only": True}


async def scrape_posts(args, out):
    """Keyword POST search. Two separate limits:
       --inspect-max  candidates to open and read (default 200)
       --max          qualifying results to return (default 20)
    Feed growth is CHECKED every scroll cycle (new cards / duplicates /
    end-of-results / stagnation), not blind 25-45 scrolls.
    Exit code: 0 complete (incl. genuine no-results / fewer-than-asked after a
    full search) / 2 incomplete (inspection limit hit or extraction failure,
    partial results still saved and clearly labeled)."""
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    DIAG["mode"] = "posts"
    DIAG["keyword"] = args.query
    if not STATE_FILE.exists() or not state_has_login():
        console.print("[red]No active login session. Run:[/red]")
        console.print("[red]  python fb_scraper.py login --cookies cookies.json[/red]")
        return 2
    since = until = None
    if args.posted_since:
        try:
            since = datetime.strptime(args.posted_since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-since '{args.posted_since}' - YYYY-MM-DD.[/red]")
            return 2
    if args.posted_until:
        try:
            until = datetime.strptime(args.posted_until, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-until '{args.posted_until}' - YYYY-MM-DD.[/red]")
            return 2
    if args.active_within is not None:
        since_active = datetime.now() - timedelta(days=args.active_within)
        if since is None or since_active > since:
            since = since_active
    max_posts = min(max(int(args.max), 1), 60)
    inspect_max = min(max(int(args.inspect_max), max_posts), 500)
    DIAG["inspection_limit"] = inspect_max
    s_date = since.date() if since is not None else None
    u_date = until.date() if until is not None else None

    browser = None
    try:
        async with async_playwright() as p:
            browser, ctx = await _new_context(p, storage_state=str(STATE_FILE),
                                              headless=getattr(args, "headless", False))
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
                try:
                    await page.screenshot(path=str(out / "debug_posts.png"), full_page=True)
                    (out / "debug_posts.html").write_text(await page.content(), encoding="utf-8")
                except Exception:
                    pass
                DIAG["incomplete_reason"] = "session_rejected"
                DIAG["search_incomplete"] = True
                _print_diag()
                await browser.close()
                browser = None
                return 2

            snap = await _page_snapshot(page)
            DIAG["final_url"] = snap["url"]
            DIAG["page_title"] = snap["title"]
            DIAG["body_sample"] = snap["body_sample"][:200]
            DIAG["restriction"] = snap["restricted"] or ""
            console.print(f"[dim]final url: {snap['url']}[/dim]")
            console.print(f"[dim]page title: {snap['title']}[/dim]")
            console.print(f"[dim]containers: {snap['containers']}  anchors: {snap['anchors']}"
                          + (f"  restriction: {snap['restricted']}" if snap["restricted"] else "") + "[/dim]")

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

            # ── Stage 1: collect candidate cards with GROWTH CHECKS. ──
            cards, order = {}, []
            scrolls, stagnant = 0, 0
            feed_exhausted = False
            while len(order) < inspect_max and scrolls < 80 and stagnant < 4 \
                    and not feed_exhausted:
                try:
                    found = await page.evaluate(CARD_COLLECT_JS)
                except Exception:
                    found = []
                added = 0
                for c in found or []:
                    ident = c.get("identity")
                    if not ident:
                        continue
                    if ident in cards:
                        old = cards[ident]
                        if len(c.get("text", "")) > len(old.get("text", "")):
                            old["text"] = c["text"]
                            old["hrefs"] = c["hrefs"]
                            old["pairs"] = c.get("pairs", old.get("pairs", []))
                    else:
                        cards[ident] = c
                        order.append(ident)
                        added += 1
                        _diag_bump("anchors_extracted", len(c.get("hrefs") or []))
                _diag_bump("result_cards_detected", added)

                # Expand every visible "See more" INSIDE the results column,
                # then re-collect so expanded text is what we match against.
                st = await _expand_see_more(page, scope="[role='main']", max_rounds=2)
                _bump_see_more(st)
                if st.get("expanded"):
                    try:
                        for c in (await page.evaluate(CARD_COLLECT_JS) or []):
                            ident = c.get("identity")
                            if ident and ident in cards and \
                                    len(c.get("text", "")) > len(cards[ident]["text"]):
                                cards[ident]["text"] = c["text"]
                                cards[ident]["hrefs"] = c["hrefs"]
                                cards[ident]["pairs"] = c.get("pairs", cards[ident].get("pairs", []))
                    except Exception:
                        pass

                try:
                    DIAG["result_containers"] = await page.eval_on_selector_all(
                        "[role='main'] [role='article']", "els => els.length")
                    DIAG["anchors_total"] = await page.eval_on_selector_all(
                        "[role='main'] a[href]", "els => els.length")
                    _h = await page.eval_on_selector_all(
                        "[role='main'] a[href]", "els => els.slice(0, 25).map(e => e.href)")
                    DIAG["sample_hrefs"] = [x for x in (_h or []) if x][:15]
                except Exception:
                    pass
                console.print(f"  found {len(order)} post candidates (scroll {scrolls + 1})"
                              f"  [containers: {DIAG.get('result_containers', 0)},"
                              f" anchors: {DIAG.get('anchors_total', 0)}]")
                try:
                    body_now = await page.inner_text("body")
                except Exception:
                    body_now = ""
                if END_OF_RESULTS_PAT.search(body_now or ""):
                    feed_exhausted = True
                    DIAG["end_of_results_detected"] = True
                    console.print("  [dim]end-of-results marker detected - feed exhausted[/dim]")
                before = len(order)
                await page.mouse.wheel(0, 3200)
                await human_pause(2, 3.5)
                scrolls += 1
                stagnant = stagnant + 1 if (len(order) == before and not st.get("expanded")) else 0

            DIAG["feed_exhausted"] = feed_exhausted
            DIAG["post_links_matched"] = len(order)

            if not order:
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
                    console.print(f"[red]  -> Facebook restricted access"
                                  f" ({snap['restricted']}). The search never ran.[/red]")
                    DIAG["incomplete_reason"] = f"restricted:{snap['restricted']}"
                elif snap["containers"] == 0 and snap["anchors"] == 0:
                    console.print("[red]  -> Facebook did NOT load results"
                                  " (empty main region). Page saved to debug_posts.png/html.[/red]")
                    DIAG["incomplete_reason"] = "results_not_loaded"
                elif snap["anchors"] > 0 and snap["containers"] == 0:
                    console.print("[yellow]  -> extraction failure: anchors exist but no"
                                  " result containers; sample hrefs in _diag.sample_hrefs.[/yellow]")
                    DIAG["incomplete_reason"] = "extraction_no_containers"
                else:
                    console.print("[yellow]  -> Facebook returned NO results for this keyword.[/yellow]")
                    DIAG["incomplete_reason"] = "facebook_exposed_no_results"
                DIAG["search_incomplete"] = DIAG["incomplete_reason"] != "facebook_exposed_no_results"
                _print_diag()
                console.print(f"[yellow]Saved: {out / 'debug_posts.png'} and {out / 'debug_posts.html'}[/yellow]")
                await browser.close()
                browser = None
                return 2 if DIAG["search_incomplete"] else 0

            # ── Stage 2: inspect CONTENT in the SAME browser session. ──
            console.print(f"[green]Inspecting up to {inspect_max} candidates for '{args.query}'...[/green]")
            qualifying, inspected = [], 0
            tab = await ctx.new_page()
            for ident in order:
                if inspected >= inspect_max or len(qualifying) >= max_posts:
                    break
                card = cards[ident]
                ev = match_evidence(card.get("text", ""), card.get("hrefs", []), args.query)
                if ev is None:
                    _diag_bump("rejected_no_keyword_match")
                    continue
                if not card.get("post"):
                    rec = _card_record(card, ev)
                    dfs = _date_filter_status(rec.get("timestamp"), s_date, u_date)
                    if dfs == "outside_range":
                        _diag_bump("rejected_date")
                        continue
                    rec["date_filter_status"] = dfs
                    _diag_bump("permalink_unknown")
                    _diag_bump("card_only_records")
                    _diag_bump("keyword_matches")
                    if rec.get("author"):
                        _diag_bump("author_found")
                    if rec.get("timestamp"):
                        _diag_bump("date_found")
                    qualifying.append(rec)
                    continue
                rec = await extract_post(tab, card["post"])
                inspected += 1
                _diag_bump("candidates_inspected")
                console.print(f"  [{inspected}/{min(len(order), inspect_max)}] {card['post'][:80]}")
                full_hrefs = (rec.get("all_hrefs") or []) + \
                             [l.get("url") for l in (rec.get("external_links") or [])]
                full_ev = match_evidence(rec.get("text"), full_hrefs, args.query) or ev
                if full_ev is None:
                    _diag_bump("rejected_no_keyword_match")
                    continue
                dfs = _date_filter_status(rec.get("timestamp"), s_date, u_date)
                if dfs == "outside_range":
                    _diag_bump("rejected_date")
                    rec["date_filter_status"] = dfs
                    continue
                rec["date_filter_status"] = dfs
                rec["match_type"] = full_ev["type"]
                rec["match_evidence"] = full_ev["evidence"]
                _diag_bump("keyword_matches")
                qualifying.append(rec)
                await human_pause(1.5, 3.0)
            await browser.close()
            browser = None
    except Exception as e:
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        console.print(f"[red]Posts search crashed: {str(e)[:200]}[/red]")
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "internal_exception"
        _print_diag()
        return 1

    # ── Stage 3: dedupe, sort, honest status, FULL reports. ──
    seen_post_keys = set()
    uniq = []
    for r in qualifying:
        k = r.get("post_permalink") or r.get("url") or \
            f"{r.get('author')}|{r.get('timestamp')}|{(r.get('text') or '')[:60]}"
        if k in seen_post_keys:
            continue
        seen_post_keys.add(k)
        uniq.append(r)
    uniq.sort(key=lambda r: (r.get("timestamp") or 0), reverse=True)

    DIAG["qualifying_results"] = len(uniq)
    DIAG["inspection_limit_reached"] = inspected >= inspect_max and len(uniq) < max_posts
    if len(uniq) >= max_posts:
        DIAG["search_incomplete"] = False
        DIAG["incomplete_reason"] = ""
        DIAG["search_complete_partial"] = False
    elif DIAG["inspection_limit_reached"]:
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "inspection_limit_reached"
    elif feed_exhausted:
        # The feed genuinely ran out - a COMPLETE search that simply found
        # fewer matches than requested. Not an error, reported separately.
        DIAG["search_incomplete"] = False
        DIAG["incomplete_reason"] = ""
        DIAG["search_complete_partial"] = True
    else:
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "facebook_exposed_limited_candidates"

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path, txt_path, html_path = write_post_reports(uniq, DIAG, out, stamp)

    console.print(f"\n[green]Kept {len(uniq)} qualifying posts after inspecting"
                  f" {inspected} candidates (limit {inspect_max}, wanted {max_posts}).[/green]")
    if DIAG["search_incomplete"]:
        console.print(f"[yellow]Search incomplete: {DIAG['incomplete_reason']} -"
                      f" returning the {len(uniq)} that qualified (partial, clearly labeled)."
                      " Increase --inspect-max or broaden the keyword/date range.[/yellow]")
    elif DIAG["search_complete_partial"]:
        console.print("[yellow]Complete search, but Facebook's feed was exhausted before"
                      f" your requested count - {len(uniq)} delivered (partial by source, not by failure).[/yellow]")
    _print_diag()
    console.print(f"Saved:\n  {json_path}\n  {txt_path}\n  {html_path}")
    return 2 if DIAG["search_incomplete"] else 0


RESTRICT_PATTERNS = [
    ("checkpoint", r"checkpoint|two-step verification|confirm your identity|identity check"),
    ("login_wall", r"log in to continue|you must log in|login or sign up"),
    ("restricted", r"restricted|unusual activity|temporarily blocked|action blocked|you can't use this feature"),
    ("rate_limited", r"too many requests|try again later|please wait a few minutes"),
]


async def _page_snapshot(page):
    """What the browser ACTUALLY sees: final URL, title, body sample,
    container/anchor counts, restriction indicators. Reads the live DOM."""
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
    d = DIAG
    lines = [
        "---- search diagnostics ----",
        f"mode: {d['mode']}   keyword: {d['keyword']!r}",
        f"search url: {d['search_url']}",
        f"final page url: {d.get('final_url', '')}",
        f"page title: {d.get('page_title', '')}",
        f"page body sample: {d.get('body_sample', '')[:150]}",
        f"visible result containers: {d.get('result_containers', 0)}",
        f"anchors in main region: {d.get('anchors_total', 0)}",
        f"candidate post cards matched: {d.get('post_links_matched', 0)}",
        f"restriction indicator: {d.get('restriction', '(none)')}",
        f"feed exhausted (end-of-results detected): {d.get('feed_exhausted', False)}",
        f"result cards detected: {d['result_cards_detected']}",
        f"candidates inspected: {d['candidates_inspected']} (limit {d['inspection_limit']})",
        f"anchors extracted: {d['anchors_extracted']}",
        f"urls -> post:{d['post_urls']} profile:{d['profile_urls']} page:{d['page_urls']} "
        f"group:{d['group_urls']} external:{d['external_urls']}",
        f"see more: found {d['see_more_found']} / clicked {d['see_more_clicked']} / "
        f"failed {d['see_more_failed']} / expanded {d['see_more_expanded']}",
        f"posts fully expanded: {d['posts_expanded']}   still truncated: {d['still_truncated']}",
        f"authors identified: {d.get('author_found', 0)}   dates extracted: {d.get('date_found', 0)}",
        f"cards without post permalink (kept, card-level): {d.get('permalink_unknown', 0)}",
        f"keyword matches: {d['keyword_matches']}   no-match rejects: {d['rejected_no_keyword_match']}",
        f"rejected by filter -> date:{d['rejected_date']} country:{d['rejected_country']} "
        f"age:{d['rejected_age']} activity:{d['rejected_activity']}",
        f"qualifying results returned: {d['qualifying_results']}",
        f"inspection limit reached: {d['inspection_limit_reached']}",
        f"complete search, fewer than requested: {d.get('search_complete_partial', False)}",
        f"search incomplete: {d['search_incomplete']} ({d['incomplete_reason']})",
        "----------------------------",
    ]
    for ln in lines:
        _print_line("[dim]" + ln + "[/dim]")


async def scrape(args):
    """PEOPLE / PAGES mode. Exit codes: 0 complete / 2 incomplete."""
    if args.type == "posts":
        return await scrape_posts(args, Path(args.out))
    if not STATE_FILE.exists():
        console.print("[red]No session. Run: python fb_scraper.py login[/red]")
        return 2
    if not state_has_login():
        console.print("[red]fb_state.json has NO active login (missing c_user/xs cookies).[/red]")
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    DIAG["mode"] = args.type
    DIAG["keyword"] = args.query
    max_results = min(max(int(args.max), 1), 60)
    inspect_max = min(max(int(args.inspect_max), max_results), 500)
    DIAG["inspection_limit"] = inspect_max

    async with async_playwright() as p:
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE),
                                          headless=getattr(args, "headless", False))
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
        if any(bit in current_url for bit in CHALLENGE_URL_BITS) or not logged_in:
            console.print("[red]Session rejected on the search page (checkpoint or logged out).[/red]")
            try:
                await page.screenshot(path=str(out / "debug_search.png"), full_page=True)
                (out / "debug_search.html").write_text(await page.content(), encoding="utf-8")
            except Exception:
                pass
            DIAG["search_incomplete"] = True
            DIAG["incomplete_reason"] = "session_rejected"
            _print_diag()
            await browser.close()
            return 2
        try:
            await page.wait_for_selector('div[role="main"] a[href]', timeout=15000)
        except Exception:
            pass
        await human_pause(2, 4)

        # Stage 1: candidate cards (profile URL + card text + every href).
        card_map, scrolls, stagnant = {}, 0, 0
        while len(card_map) < inspect_max and scrolls < args.max_scrolls and stagnant < 4:
            try:
                rows = await page.evaluate(CARD_COLLECT_JS)
            except Exception:
                rows = []
            added = 0
            for r in rows or []:
                h = r.get("post") or (r.get("hrefs") or [None])[0]
                if not h:
                    continue
                base = h.split("?")[0].rstrip("/")
                m = re.match(r"^https://(?:www\.)?facebook\.com/([A-Za-z0-9._-]+)$", base)
                if not m or m.group(1).lower() in EXCLUDED_SLUGS:
                    continue
                if base not in card_map:
                    card_map[base] = {"url": base, "text": r.get("text", ""),
                                      "hrefs": r.get("hrefs", [])}
                    added += 1
                    _diag_bump("anchors_extracted", len(r.get("hrefs") or []))
            _diag_bump("result_cards_detected", added)
            console.print(f"  found {len(card_map)} candidate cards (scroll {scrolls + 1})")
            before = len(card_map)
            await page.mouse.wheel(0, 3000)
            await human_pause(2, 3.5)
            scrolls += 1
            stagnant = stagnant + 1 if len(card_map) == before else 0

        if not card_map:
            shot = out / "debug_search.png"
            html_path = out / "debug_search.html"
            try:
                await page.screenshot(path=str(shot), full_page=True)
                html_path.write_text(await page.content(), encoding="utf-8")
                console.print(f"[yellow]0 candidate cards found. Saved {shot} and {html_path}[/yellow]")
            except Exception:
                pass
        await browser.close()

    # Stage 2: keyword-match on CARD CONTENT (name is NOT required).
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
    console.print(f"[green]{len(matched_cards)} / {len(card_map)} candidates match '{args.query}'"
                  " on card content (incl. link destinations).[/green]")
    if not matched_cards:
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "no_keyword_match_on_any_card"
        _print_diag()
        console.print("[yellow]0 matched. The keyword was not found in any result card's text or links.[/yellow]")
        return 2

    # Stage 3: visit matched profiles until qualifying count or limit.
    since = until = None
    if args.posted_since:
        try:
            since = datetime.strptime(args.posted_since, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-since date '{args.posted_since}' - use YYYY-MM-DD.[/red]")
            return 2
    if args.posted_until:
        try:
            until = datetime.strptime(args.posted_until, "%Y-%m-%d")
        except ValueError:
            console.print(f"[red]Bad --posted-until date '{args.posted_until}' - use YYYY-MM-DD.[/red]")
            return 2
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
        browser, ctx = await _new_context(p, storage_state=str(STATE_FILE),
                                          headless=getattr(args, "headless", False))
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

    console.print(f"\n[green]Kept {len(results)} / {inspected} inspected after filters"
                  f" (wanted {max_results}).[/green]")
    if DIAG["search_incomplete"]:
        console.print(f"[yellow]Search incomplete: {DIAG['incomplete_reason']}"
                      " - partial results returned and clearly labeled.[/yellow]")
    if args.active_within is not None:
        console.print(f"[dim]{unknown_activity} kept with unknown activity.[/dim]")
    _print_diag()
    console.print(f"Saved:\n  {json_path}\n  {csv_path}")
    return 2 if DIAG["search_incomplete"] else 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="check the saved Facebook session")
    sub.add_parser("verify", help="detailed session check")

    l = sub.add_parser("login", help="save your FB session (run once)")
    l.add_argument("--cookies", help="Cookie-Editor export to import instead of manual login")

    s = sub.add_parser("scrape", help="run a search")
    s.add_argument("--query", required=True)
    s.add_argument("--type", choices=["people", "pages", "posts"], default="pages")
    s.add_argument("--country", help="ISO code e.g. GB, US, DE")
    s.add_argument("--min-age-years", type=int)
    s.add_argument("--active-within", type=int)
    s.add_argument("--posted-since", help="YYYY-MM-DD")
    s.add_argument("--posted-until", help="YYYY-MM-DD")
    s.add_argument("--max", type=int, default=20, help="QUALIFYING results wanted (default 20)")
    s.add_argument("--inspect-max", type=int, default=200,
                   help="CANDIDATE cards to inspect while searching (default 200)")
    s.add_argument("--max-scrolls", type=int, default=25)
    s.add_argument("--out", default="./results")
    s.add_argument("--headless", action="store_true")

    args = ap.parse_args()
    rc = 0
    try:
        if args.cmd == "doctor":
            asyncio.run(doctor())
        elif args.cmd == "verify":
            asyncio.run(verify_detailed())
        elif args.cmd == "login":
            asyncio.run(login(cookies_file=args.cookies))
        elif args.cmd == "scrape":
            rc = asyncio.run(scrape(args)) or 0
        else:
            ap.print_help()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user (Ctrl+C). Session files are safe.[/yellow]")
        rc = 130
    # Honest exit codes: 0 = complete, 2 = incomplete search (partial results
    # were still saved), 1 = unexpected crash, 130 = Ctrl+C.
    sys.exit(rc)


if __name__ == "__main__":
    main()
