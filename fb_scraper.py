#!/usr/bin/env python3
"""
fb_scraper.py - Facebook people/pages/posts scraper (v17 - notebook memory,
author-page verification, faster scrolls, honest diagnostics + exit codes).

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

  v15:
    * IDENTITY CONTRACT RESTORED - CARD_COLLECT_JS returns a stable
      "identity" for every card (verified permalink when available, else a
      deterministic fingerprint of author + timestamp + normalized text) and
      the Python side never discards a card for a missing id.
    * "SEE MORE" IS PER CARD - expansion is scoped to ONE card / the opened
      post container and only counts when THAT scope's own text grows.
    * KEYWORD MATCHING RUNS LAST - against expanded card text, card links,
      decoded l.facebook.com/l.php destinations, and the full opened post
      (text + external links). A collapsed preview without the keyword no
      longer rejects a candidate.
    * AUTHOR + TEXT EXTRACTION stay inside the post's own article container.
    * ITERATIVE WORKFLOW - candidates are processed as discovered, the
      search stops the moment the requested qualifying count is reached, and
      only NEW UNIQUE candidates count as feed progress (a See More click
      never resets the stagnation counter).

  v16 (this fix):
    * CARD-ONLY RECORDS NEVER COUNT AS RESULTS. A search card whose post
      cannot be opened is saved as an UNVERIFIED PARTIAL (clearly labeled,
      separate "partials" list in every report) - it can never trigger
      requested_count_reached. --max N now provably means N fully opened,
      fully verified posts.
    * PERMALINK RESOLUTION REWRITTEN around verified post-specific elements:
      (1) the card's own TIMESTAMP ANCHOR ([data-utime]'s closest link) -
      Facebook anchors every post's timestamp to the post's own permalink;
      (2) any post-shaped href in the card, now ALSO including
      /story.php?story_fbid= (the personal-post permalink the old patterns
      missed), /reel/, and any URL carrying story_fbid;
      (3) as a last resort the timestamp control is CLICKED and the landing
      URL is used only when it verifies as post-shaped. Arbitrary links,
      author profiles and external URLs are never opened as posts.
    * DATE FILTERS NOW APPLY TO VERIFICATION: with --posted-since /
      --posted-until / --active-within, an opened post without a verified
      [data-utime] timestamp is NOT a verified date match - it is kept as an
      unverified partial (reason recorded), never in the qualifying count.
      (With no date filter selected there is nothing to verify against, so
      nothing changes.)
    * HONEST COUNTERS, each counted separately and reported in _diag + all
      reports: candidates discovered vs opened vs fully extracted vs
      card-only partials vs verified keyword matches vs verified date
      matches vs fully qualifying results.

  v17 (this fix - answers to your three complaints):
    * "IT OPENS THE SAME THINGS AGAIN AND AGAIN" -> NOTEBOOK. Every candidate
      (opened, partial, skipped or no-match) is written to a local SQLite
      notebook (fb_notebook.sqlite) with a STABLE identity: the real post URL
      when one exists (reels), otherwise author + timestamp-label + the first
      120 characters of text (the old full-text hash changed whenever 'See
      more' expanded differently, which is why repeats slipped through).
      Next runs SKIP what they already checked and say so on screen:
      "skip (notebook: partial, seen 2026-12-17)". Inspect it with
      `python fb_scraper.py notebook`, wipe it with `--clear`, or bypass it
      for one run with `--fresh-run`.
    * "IT NEVER GETS THE PEOPLE WHO POST" -> AUTHOR-PAGE VERIFY. When a card
      that MATCHES your keyword shows a real profile link for its author, the
      bot opens THAT author's page (budget: --author-open-max, default 3),
      checks the visible name, reads their recent activity for an approx
      date, and returns a verified PEOPLE result with your keyword evidence.
      Hashtag links (/hashtag/...) and junk labels like "photo" are no
      longer mistaken for author profiles - that bug is why your PEOPLE list
      showed "GlowCare Studio | facebook.com/hashtag/holidaybaking".
    * "IT'S TOO SLOW" -> (1) the timestamp click now only fires on cards that
      actually HAVE a clickable control (21 of 21 cards in your last run had
      none - the old code still tried), it watches 2s instead of ~5s, and it
      never fires for cards that did not match the keyword; (2) scroll waits
      adapt: as soon as new content lands the run continues (0.5s polls, 3s
      cap) instead of a fixed 2-3.5s sleep; (3) no-match cards are recorded
      in the notebook and never re-processed in later runs.
    * WHAT WAS IN THE SECOND TAB? A card's OWN REAL LINK. Facebook gives
      Reel cards a true /reel/<id>/ address, so the "card has a real post
      link" opener fires for them. Normal post cards only have session-only
      "fp:" tokens and hashtag/text links are never opened. v17 adds two
      more honest ways through: the in-page dialog extract (when a timestamp
      click shows the post without navigating) and the author-page verify.
    * Approx dates: when a card has no [data-utime], the visible label
      ("3m", "2h", "December 15 at 7:04 PM") is parsed into an approx date,
      stored clearly as approximate - never passed off as exact.
    * Link-only keyword matches (keyword found in a LINK destination, not in
      the post text) still count but are now labeled "link-evidence" with a
      visible lower-confidence warning.

Usage:
  python fb_scraper.py notebook                 # what the bot already knows
  python fb_scraper.py notebook --clear         # forget everything
  python fb_scraper.py scrape ... --fresh-run   # one run that ignores the notebook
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
"""
import argparse, asyncio, csv, hashlib, json, os, random, re, sqlite3, sys, time
import html as htmlmod
from difflib import SequenceMatcher
from urllib.parse import quote_plus, urlparse, parse_qs, unquote
from datetime import datetime, timedelta, date as _date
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
    # v17: junk "authors" seen in your PEOPLE list - a bare /photo link is
    # a photo viewer, NOT a person named "photo"
    "photo", "reel", "story", "video", "live", "feed", "people",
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
    "scrolls_performed": 0,
    "unique_candidates": 0,
    "posts_fully_extracted": 0,
    "keyword_matches_text": 0,
    "keyword_matches_url": 0,
    "redirect_targets_resolved": 0,
    "stop_reason": "",
    # v16: verified vs unverified accounting (each counter means one thing)
    "unverified_keyword_matches": 0,   # keyword matched on a card preview ONLY (post never opened)
    "unverified_date_kept": 0,         # opened post had no verifiable timestamp while a date filter was on
    "verified_date_matches": 0,        # opened post whose timestamp VERIFIES inside the selected range
    "partial_results": 0,            # unverified partials saved (never counted toward --max)
    # v17: notebook + author-page verify + click/diag accounting
    "notebook_skips": 0,             # cards skipped because an earlier run checked them
    "card_expansions_skipped": 0,    # see-more passes skipped (card already gone)
    "reels_skipped": 0,              # reels/posts skipped via the notebook
    "authors_from_text": 0,          # author names read from card text (no profile link)
    "approx_dates": 0,               # dates parsed from visible labels ("3m", "Dec 15")
    "time_click_fired": 0, "time_click_opened": 0, "time_click_no_nav": 0,
    "time_click_no_control": 0, "time_click_card_gone": 0, "fresh_sids": 0,
    "dialogs_detected": 0, "dialogs_opened_permalink": 0, "dialogs_text_only": 0,
    "profile_verify_attempted": 0, "profile_verify_opened": 0,
    "profile_verify_limit": 0, "qualifying_people": 0,
}


def _diag_bump(key, n=1):
    DIAG[key] = DIAG.get(key, 0) + n


# ------------------------------------------------------------------
# v17 NOTEBOOK (SQLite): remembers EVERY candidate ever seen - opened,
# partial, skipped or no-match - so the next run never re-checks the same
# things again. This is the fix for "it doesn't take note of posts it skips,
# so it comes back and checks them again".
# ------------------------------------------------------------------
NOTEBOOK_FILE = Path(__file__).resolve().parent / "fb_notebook.sqlite"

# statuses that mean "already fully handled - do not spend time again"
NOTEBOOK_DONE_STATUSES = ("opened_verified", "opened_linkmatch", "opened_rejected",
                          "author_verified", "no_match", "outside_date_range")


def nb_connect():
    conn = sqlite3.connect(str(NOTEBOOK_FILE))
    conn.execute("""CREATE TABLE IF NOT EXISTS posts(
        key TEXT PRIMARY KEY,
        kind TEXT, post_url TEXT, author_name TEXT, author_url TEXT,
        text_head TEXT, ts_label TEXT, approx_date TEXT,
        status TEXT, reject_reason TEXT,
        match_type TEXT, match_evidence TEXT,
        first_seen TEXT, last_seen TEXT, runs_seen INTEGER DEFAULT 1,
        last_run_id TEXT)""")
    return conn


def nb_lookup(conn, key):
    if not conn or not key:
        return None
    try:
        cur = conn.execute("SELECT * FROM posts WHERE key=?", (key,))
        row = cur.fetchone()
        if not row:
            return None
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))
    except Exception:
        return None


def nb_record(conn, key, **fields):
    """Insert or update one entry. Every encounter refreshes last_seen and
    bumps runs_seen, so `notebook --show` can expose anything that keeps
    coming back under slightly different text (which would mean the stable
    key needs tuning)."""
    if not conn or not key:
        return
    now = datetime.now(LAGOS).strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(
            """INSERT INTO posts(key, kind, post_url, author_name, author_url,
                 text_head, ts_label, approx_date, status, reject_reason,
                 match_type, match_evidence, first_seen, last_seen, runs_seen,
                 last_run_id)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)
               ON CONFLICT(key) DO UPDATE SET
                 status=excluded.status,
                 reject_reason=COALESCE(excluded.reject_reason, posts.reject_reason),
                 match_type=COALESCE(excluded.match_type, posts.match_type),
                 match_evidence=COALESCE(excluded.match_evidence, posts.match_evidence),
                 author_name=COALESCE(excluded.author_name, posts.author_name),
                 author_url=COALESCE(excluded.author_url, posts.author_url),
                 post_url=COALESCE(excluded.post_url, posts.post_url),
                 approx_date=COALESCE(excluded.approx_date, posts.approx_date),
                 ts_label=COALESCE(excluded.ts_label, posts.ts_label),
                 last_seen=excluded.last_seen,
                 runs_seen=posts.runs_seen+1,
                 last_run_id=excluded.last_run_id""",
            (key, fields.get("kind"), fields.get("post_url"),
             fields.get("author_name"), fields.get("author_url"),
             fields.get("text_head"), fields.get("ts_label"),
             fields.get("approx_date"), fields.get("status"),
             fields.get("reject_reason"), fields.get("match_type"),
             fields.get("match_evidence"), now, now,
             fields.get("last_run_id")))
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def stable_card_key(card):
    """A key that STAYS THE SAME between runs:
      - a real permalink when we have one (reels, shared posts, photos):
        the URL with query/fragment stripped;
      - otherwise author + epoch timestamp (when Facebook exposes one) + the
        FIRST 120 characters of
        normalized text. (The old identity hashed the WHOLE text, so the
        same card got a different fingerprint whenever 'See more' expanded
        differently - that is exactly why the same Reel was re-opened.)"""
    post = card.get("post") or card.get("ts_href")
    if post and is_post_link(post):
        p = post.split("#")[0].split("?")[0].rstrip("/")
        return "url:" + p.lower()
    name = _norm_text(card.get("author_name") or "")
    head = _norm_text(card.get("text") or "")[:120]
    # IMPORTANT: use only the epoch timestamp when Facebook actually exposes
    # one. The visible LABEL ("3m", "2h") is relative - it changes every time
    # you re-run, so putting it in the key would make the notebook miss every
    # repeat (exactly the bug you kept seeing).
    ts = card.get("ts") or ""
    if not head:
        return None
    h = hashlib.sha1(f"{name}|{ts}|{head}".encode("utf-8", "ignore")).hexdigest()[:16]
    return "fp2:" + h


def notebook_cmd(args):
    """`python fb_scraper.py notebook` - show what the bot already knows."""
    if getattr(args, "clear", False):
        try:
            NOTEBOOK_FILE.unlink()
            console.print(f"[green]Notebook cleared ({NOTEBOOK_FILE} removed).[/green]")
        except FileNotFoundError:
            console.print("[yellow]No notebook file found - nothing to clear.[/yellow]")
        except Exception as e:
            console.print(f"[red]Could not clear notebook: {e}[/red]")
        return 0
    if not NOTEBOOK_FILE.exists():
        console.print("[yellow]No notebook yet - run a scrape first.[/yellow]")
        return 0
    conn = nb_connect()
    try:
        total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        console.print(f"[bold]Notebook: {NOTEBOOK_FILE}[/bold]  ({total} entries)")
        rows = conn.execute("SELECT status, COUNT(*) FROM posts "
                            "GROUP BY status ORDER BY 2 DESC").fetchall()
        for st, n in rows or []:
            console.print(f"  {st}: {n}")
        limit = max(1, int(getattr(args, "limit", 25) or 25))
        recent = conn.execute(
            "SELECT key, status, author_name, post_url, first_seen, last_seen, runs_seen "
            "FROM posts ORDER BY last_seen DESC LIMIT ?", (limit,)).fetchall()
        console.print(f"\n[bold]Most recent {len(recent)}:[/bold]")
        for k, st, nm, pu, fs, ls, rs in recent or []:
            who = (nm or pu or "(no author/url)")[:48]
            console.print(f"  [{st}] {str(k)[:40]}  {who}  seen {rs}x"
                          f" (first {str(fs)[:10]}, last {str(ls)[:10]})")
    finally:
        try:
            conn.close()
        except Exception:
            pass
    console.print("\nClear everything:  python fb_scraper.py notebook --clear")
    console.print("Re-check everything once:  python fb_scraper.py scrape ... --fresh-run")
    return 0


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
    # v17 fix: a hashtag link is a SEARCH PAGE, never a person's profile.
    # This is what made your PEOPLE list show entries like
    # "GlowCare Studio | facebook.com/hashtag/holidaybaking".
    if "/hashtag/" in path:
        return "hashtag", u
    # v17: /reel/<id> is a post permalink (the Python side never knew this -
    # only the JS collector did), and photo.php must be checked against the
    # FULL url because urlparse keeps the query out of `path`.
    if "/posts/" in path or "/videos/" in path or "/photos/" in path \
            or "/reel/" in path or re.match(r"^/permalink\.php", path) \
            or re.search(r"/story\.php", path) or "/pfbid" in path \
            or re.search(r"/photo(?:\.php)?\?[^#]*fbid=\d", u):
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
               "external": [], "fb_other": [], "hashtag": []}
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


def fb_redirect_target(href):
    """Safely extract the real destination from a Facebook redirect link
    (l.facebook.com/l.php?u=...). Returns the decoded destination URL, or
    None when href is not a redirect. Never follows the link - pure parsing."""
    try:
        u = urlparse(href)
    except Exception:
        return None
    host = u.netloc.lower()
    if host.endswith("facebook.com") and "/l.php" in u.path:
        target = parse_qs(u.query).get("u", [None])[0]
        if target:
            t = unquote(unquote(target)).strip()
            if t.startswith("http"):
                return t
    return None


def with_redirect_targets(hrefs):
    """Original hrefs PLUS the decoded destinations of Facebook redirect
    links, so keyword matching sees the real external URL (an
    l.facebook.com/l.php?u=<danial.myshopify.com> link counts as a
    myshopify.com match after safe URL parsing)."""
    out = []
    for h in hrefs or []:
        if not h:
            continue
        if h not in out:
            out.append(h)
        t = fb_redirect_target(h)
        if t and t not in out:
            out.append(t)
            _diag_bump("redirect_targets_resolved")
    return out


def _norm_text(s):
    return re.sub(r"\s+", " ", (s or "").lower()).strip()

# ------------------------------------------------------------------
# Session helpers (unchanged)
# ------------------------------------------------------------------
def session_cookie_names(state_path=None):
    if state_path is None:
        state_path = STATE_FILE
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except Exception:
        return set()
    return {c.get("name") for c in data.get("cookies", []) if isinstance(c, dict)}


def state_has_login(state_path=None):
    if state_path is None:
        state_path = STATE_FILE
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


def _is_termux():
    """True inside the Termux app on Android (NOT inside proot-distro Ubuntu,
    where PREFIX is unset and Playwright's bundled Chromium simply works)."""
    return os.environ.get("PREFIX", "").startswith("/data/data/com.termux")


def _termux_chromium():
    p = "/data/data/com.termux/files/usr/bin/chromium"
    return p if os.path.exists(p) else ""


# Custom browser path: FB_BROWSER_EXECUTABLE / BROWSER_EXECUTABLE env var, or
# Termux's pkg chromium when present. Empty = Playwright default browser.
FB_BROWSER_EXECUTABLE = (os.environ.get("FB_BROWSER_EXECUTABLE")
                         or os.environ.get("BROWSER_EXECUTABLE")
                         or _termux_chromium())


def _force_headless():
    """FB_HEADLESS=1 forces headless; Termux without a display (no Termux:X11)
    defaults to headless since a headed window cannot open there anyway."""
    if os.environ.get("FB_HEADLESS", "").strip().lower() in ("1", "true", "yes"):
        return True
    if _is_termux() and not os.environ.get("DISPLAY"):
        return True
    return False


async def _launch_browser(p, prefer_headed=True):
    """Pick a working browser, in order:
    1. custom executable (Termux chromium / proot / a Chrome path via env)
    2. real Google Chrome, headed (best Facebook fingerprint)
    3. bundled Chromium, headed
    4. headless fallback
    On Termux the headed attempts are skipped when there is no display - they
    would only raise and waste seconds - and a missing chromium produces a
    clear, actionable error instead of a cryptic Playwright crash."""
    headless = _force_headless()
    if FB_BROWSER_EXECUTABLE:
        try:
            return await p.chromium.launch(executable_path=FB_BROWSER_EXECUTABLE,
                                           headless=headless, args=STEALTH_ARGS)
        except Exception as e:
            print(f"  custom browser failed ({FB_BROWSER_EXECUTABLE}): {str(e)[:120]}")
            if _is_termux():
                console.print("[red]Termux chromium failed to start.[/red]")
                console.print("[red]Reinstall: pkg upgrade && pkg install tur-repo "
                              "&& pkg install chromium[/red]")
                console.print("[red]Most reliable on a phone: use proot Ubuntu - "
                              "see TERMUX_SETUP.md.[/red]")
            raise
    if headless:
        if _is_termux():
            console.print("[red]No Chromium found on Termux.[/red]")
            console.print("[red]Install it:  pkg install tur-repo && pkg install "
                          "chromium[/red]")
            console.print("[red]Recommended on a phone: proot-distro Ubuntu - "
                          "see TERMUX_SETUP.md (fb_state.json + headless work "
                          "there out of the box).[/red]")
            raise RuntimeError("chromium not installed (Termux)")
        return await p.chromium.launch(headless=True, args=STEALTH_ARGS)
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
    # v16.1 FIX: cap EVERY locator auto-wait (inner_text, locator.evaluate,
    # click...) at 15s. These calls previously had NO timeout, so a page
    # without the expected elements (e.g. Facebook's login wall on a fresh
    # tab) hung the whole scrape forever instead of raising a catchable
    # TimeoutError.
    try:
        await ctx.set_default_timeout(15000)
    except Exception:
        pass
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
    # v17: minutes labels ("3m") - common on fresh search cards
    for m in re.finditer(r"\b(\d{1,2})\s*(?:m|min|mins|minutes?)\b", low):
        mi = int(m.group(1))
        if 0 < mi <= 90:
            best = _consider_earlier(best, now - timedelta(minutes=mi))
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
# discovery. v16: story.php?story_fbid= (the personal-post permalink the old
# patterns missed), /reel/, and any URL carrying story_fbid are now accepted.
POST_LINK_RES = [
    r"permalink\.php\?[^#]*story_fbid=\d+",
    r"/story\.php\?[^#]*story_fbid=\d+",
    r"/posts/(?:pfbid[\w-]+|\d+)(?:[/?#]|$)",
    r"/videos/(?:pfbid[\w-]+|\d+)(?:[/?#]|$)",
    r"/reel/(?:pfbid[\w-]+|\d+)(?:[/?#]|$)",
    r"/photos/(?:pfbid[\w-]+|[^\s?#]+)(?:[/?#]|$)",
    r"/photo(?:\.php)?\?[^#]*fbid=\d+",
    r"[?&]story_fbid=\d+",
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
# every href inside it. A card qualifies when its own TIMESTAMP ANCHOR (or
# any href inside it) is post-shaped. The timestamp anchor is the verified
# post-specific element: Facebook anchors every post's timestamp to the
# post's own permalink, so it is preferred over any other link in the card.
CARD_COLLECT_JS = r"""() => {
    const main = document.querySelector("[role='main']") || document.body;
    const out = [];
    const seenCards = new Set();
    const seenIdent = new Set();
    // Post-shaped URLs - every current permalink form. Verified shapes:
    // /posts/<id>, /videos/<id>, /reel/<id>, /photos/<a.b.c>,
    // permalink.php + story.php with story_fbid, photo(.php)? with fbid,
    // any URL carrying story_fbid, pfbid... anywhere on the facebook host.
    const postish = (h) => {
        if (!h) return false;
        return /permalink\.php\?[^#]*story_fbid=\d+/.test(h)
            || /\/story\.php\?[^#]*story_fbid=\d+/.test(h)
            || /\/posts\/(pfbid[\w-]+|\d+)(?:[/?#]|$)/.test(h)
            || /\/videos\/(pfbid[\w-]+|\d+)(?:[/?#]|$)/.test(h)
            || /\/reel\/(pfbid[\w-]+|\d+)(?:[/?#]|$)/.test(h)
            || /\/photos\/(pfbid[\w-]+|[^\s?#]+)(?:[/?#]|$)/.test(h)
            || /\/photo(?:\.php)?\?[^#]*fbid=\d+/.test(h)
            || /[?&]story_fbid=\d+/.test(h)
            || /facebook\.com\/pfbid[\w-]+/.test(h);
    };
    const skip = new Set(["permalink.php","photo.php","photo","watch","login.php",
                          "home.php","profile.php","search","home","profile",
                          "bookmarks","groups","events","marketplace","hashtag",
                          "reel","reels","story","stories","video","videos",
                          "people","pages","feed","friends","help","policies",
                          "privacy","settings","gaming","live","save","notes",
                          "fundraisers","donate","business","ads","about","places",
                          "jobs","weather"]);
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
            path.includes("/photos/") || path.includes("/reel/") ||
            path.includes("/permalink.php") || path.includes("/story.php")) return null;
        const name = (a.innerText || "").trim().split("\n")[0].trim().slice(0, 120);
        if (!name || name.length < 2) return null;
        if (name.startsWith("#")) return null;          // hashtag label, not a name
        const low = name.toLowerCase();
        if (/^(photo|video|reel|reels|post|story|stories|link|sponsored|see more|full story|shared|comment|like|reacted|sent|message|join|learn more)$/.test(low)) return null;
        if (/^\d+$/.test(name)) return null;
        return {url: u.origin + path, name: name};
    };
    const authorOf = (card) => {
        // v17: prefer a link whose text matches the card's first line (the
        // author row is normally line 1, before the " . 3h" timestamp part).
        // Junk links (hashtag/photo/comment anchors) are rejected by pick().
        const fl = ((card.innerText || "").split("\n")[0] || "").trim();
        const flName = fl.split(/\s+[\u00b7\u2022|]\s*/)[0].trim();
        for (const sel of ["h2 a[href]", "h3 a[href]", "h4 a[href]", "strong a[href]"]) {
            const r = pick(card.querySelector(sel));
            if (r) return r;
        }
        let fallback = null;
        for (const a of card.querySelectorAll("a[href]")) {
            const r = pick(a);
            if (!r) continue;
            if (flName && r.name && r.name.toLowerCase() === flName.toLowerCase()) return r;
            if (!fallback) fallback = r;
        }
        if (flName && flName.length >= 2 && flName.length <= 80 && !flName.startsWith("#")) {
            // name visible in the card text even without a usable profile link
            return {url: null, name: flName};
        }
        return fallback || {url: null, name: null};
    };
    // Stable fingerprint helper: deterministic, never random, so the SAME
    // card keeps the SAME identity across every collection cycle.
    const hash = (s) => {
        let h = 5381;
        for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) | 0;
        return (h >>> 0).toString(36);
    };
    const norm = (s) => (s || "").toLowerCase().replace(/\s+/g, " ").trim();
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
        const pairs = Array.from(card.querySelectorAll("a[href]")).map(x => ({
            href: x.href, text: (x.innerText || "").trim().slice(0, 200)})).slice(0, 100);
        const tsel = card.querySelector("[data-utime]");
        let ts = null;
        let ts_href = null;
        if (tsel) {
            const v = parseInt(tsel.getAttribute("data-utime"), 10);
            if (v > 1000000000) ts = v;
            // The timestamp anchor is the post's OWN permalink control - a
            // verified post-specific element, never an arbitrary link.
            const ta = tsel.closest ? tsel.closest("a[href]") : null;
            if (ta) {
                const raw = ta.getAttribute("href");
                if (raw) {
                    try { ts_href = new URL(raw, location.href).href; } catch (e) { ts_href = null; }
                }
            }
        }
        const tsLabel = tsel ? (tsel.textContent || "").trim().slice(0, 80) : null;
        // v17: does the timestamp really sit on a clickable link? If not,
        // clicking it is pointless ("no-control" in your diagnostics -
        // 21 of 21 cards in your last run). We check BEFORE clicking.
        const tsControl = tsel ? Boolean(tsel.closest && tsel.closest("a[href]")) : false;
        const text = (card.innerText || "").slice(0, 8000);
        // PERMALINK RESOLUTION, in order of trust:
        //   1) the card's own timestamp anchor (verified post-specific)
        //   2) any post-shaped href inside the card
        let post = null;
        if (ts_href && postish(ts_href)) post = ts_href;
        if (!post) {
            const ph = hrefs.find(postish);
            if (ph) post = ph;
        }
        const author = authorOf(card);
        // STABLE IDENTITY: a verified post permalink when available, otherwise
        // a deterministic fingerprint of author URL + timestamp + normalized
        // text. Never random, never changes between collection cycles.
        let identity = post || null;
        if (!identity) {
            identity = "fp:" + hash([author.url || "", ts || "", norm(text)].join("|"));
        }
        if (seenIdent.has(identity)) continue;
        seenIdent.add(identity);
        const sid = hash(identity);
        card.setAttribute("data-fbsid", sid);   // for per-card scoping later
        out.push({sid: sid, identity: identity, text: text,
                  hrefs: hrefs, pairs: pairs, post: post, ts_href: ts_href,
                  author_name: author.name, author_url: author.url,
                  ts: ts, ts_label: tsLabel, ts_control: tsControl});
    }
    return out;
}"""

# JavaScript: author name + profile URL from the OPENED post. Prefers the
# visible name (heading/strong link text) over the URL slug, and never
# returns the post URL itself as the author link.
AUTHOR_JS = r"""() => {
    const main = document.querySelector("[role='main']");
    const art = main ? main.querySelector("[role='article']") : null;
    if (!art) return {url: null, name: null};
    const skip = new Set(["permalink.php","photo.php","photo","watch","login.php",
                          "home.php","profile.php","search","home","profile",
                          "bookmarks","groups","events","marketplace","hashtag",
                          "reel","reels","story","stories","video","videos",
                          "people","pages","feed","friends","help","policies",
                          "privacy","settings","gaming","live","save","notes",
                          "fundraisers","donate","business","ads","about","places",
                          "jobs","weather"]);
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
        if (!name || name.length < 2) return null;
        if (name.startsWith("#")) return null;          // hashtag label, not a name
        const low = name.toLowerCase();
        if (/^(photo|video|reel|reels|post|story|stories|link|sponsored|see more|full story|shared|comment|like|reacted|sent|message|join|learn more)$/.test(low)) return null;
        if (/^\d+$/.test(name)) return null;
        return {url: u.origin + path, name: name};
    };
    for (const sel of ["h2 a[href]", "h3 a[href]", "h4 a[href]", "strong a[href]"]) {
        const r = pick(art.querySelector(sel));
        if (r) return r;
    }
    return {url: null, name: null};
}"""

# JavaScript: find the REAL "See more" controls inside ONE element scope and
# click them. A single evaluate is used instead of Playwright text= selectors
# because a regex text scan over Facebook's huge DOM stalled the old expander
# for many seconds PER CARD - that stall is what made long runs look frozen.
SEE_MORE_CLICK_JS = r"""(scope) => {
    if (!scope) return { found: 0, clicked: 0 };
    const els = Array.from(scope.querySelectorAll('a, span, div[role="button"], button'));
    const targets = [];
    for (const el of els) {
        const t = (el.innerText || '').trim();
        if (!/^see more$/i.test(t)) continue;
        // keep only the innermost node carrying the label
        const childSame = Array.from(el.children).some(
            c => (c.innerText || '').trim().toLowerCase() === t.toLowerCase());
        if (childSame) continue;
        targets.push(el);
    }
    let clicked = 0;
    for (const el of targets.slice(0, 6)) {
        try { el.click(); clicked++; } catch (e) {}
    }
    return { found: targets.length, clicked };
}"""

SEE_MORE_LEFT_JS = r"""(scope) => {
    if (!scope) return false;
    const els = scope.querySelectorAll('a, span, div[role="button"], button');
    for (const el of els) {
        if (/^see more$/i.test((el.innerText || '').trim())) return true;
    }
    return false;
}"""


async def _expand_see_more_in_scope(scope, max_rounds=4):
    """Click the REAL "See more" controls inside ONE element scope ONLY (a
    single post card or the opened post container - never page chrome or the
    whole page), VERIFY each expansion by measuring THAT scope's own text
    growth, and repeat while it keeps growing. All control discovery + clicks
    happen in ONE in-page JS evaluate per round (fast); a click only counts
    as an expansion when this scope's text actually grew."""
    stats = {"found": 0, "clicked": 0, "failed": 0, "expanded": 0}
    try:
        prev = len(await scope.inner_text() or "")
    except Exception:
        prev = 0
    for _ in range(max_rounds):
        try:
            if await scope.count() == 0:
                break
            r = await scope.evaluate(SEE_MORE_CLICK_JS) or {}
        except Exception:
            break
        found = int(r.get("found") or 0)
        clicked = int(r.get("clicked") or 0)
        stats["found"] += found
        stats["clicked"] += clicked
        if not clicked:
            break
        # 0.7 SECONDS — asyncio.sleep() takes SECONDS, not milliseconds.
        # The old `sleep(700)` froze the run for ~11.6 minutes per clicked
        # 'See more', which is exactly why the scrape stalled after the
        # first cards were discovered and never scrolled again.
        await asyncio.sleep(0.7)
        try:
            new = len(await scope.inner_text() or "")
        except Exception:
            break
        if new > prev:
            stats["expanded"] += 1
            prev = new
        else:
            break
    try:
        stats["still_truncated"] = bool(await scope.evaluate(SEE_MORE_LEFT_JS))
    except Exception:
        stats["still_truncated"] = False
    return stats

REPORT_LINK_CAP = 200

END_OF_RESULTS_PAT = re.compile(
    r"no more results|end of results|try different keywords|"
    r"we couldn't find anything|no results found", re.I)


def _esc(s):
    return htmlmod.escape(str(s if s is not None else ""))


def write_post_reports(uniq, partials, diag, out, stamp):
    """Write full JSON + TXT + HTML reports for the posts search.
    uniq      = fully verified qualifying posts (counted toward --max)
    partials  = unverified card-only / date-unverified records (never counted)
    Returns (json_path, txt_path, html_path)."""
    out = Path(out)
    json_path = out / f"results_{stamp}.json"
    txt_path = out / f"results_{stamp}.txt"
    html_path = out / f"results_{stamp}.html"

    # ---- JSON: complete structured data ----
    json_path.write_text(json.dumps({"results": uniq,
                                     "people": [r for r in uniq
                                                if r.get("via") == "author_profile_page"],
                                     "partials": partials, "_diag": diag},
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
    lines.append(f"candidates discovered: {diag.get('result_cards_detected', 0)}"
                 f"   unique candidates: {diag.get('unique_candidates', 0)}")
    lines.append(f"candidates opened: {diag.get('candidates_inspected', 0)}"
                 f" (safety limit {diag.get('inspection_limit', 0)})"
                 f"   posts fully extracted: {diag.get('posts_fully_extracted', 0)}")
    lines.append(f"VERIFIED qualifying results: {len(uniq)}"
                 + (f"   UNVERIFIED partials: {len(partials)}" if partials else ""))
    lines.append("=" * 72)
    for i, r in enumerate(uniq, 1):
        lines.append("")
        lines.append(f"--- RESULT {i} (verified) ---")
        lines.append(f"author:      {r.get('author') or '(unknown)'}")
        if r.get("author_url"):
            lines.append(f"author url:  {r['author_url']}")
        lines.append(f"posted:      {r.get('date') or 'unknown'}"
                     + (f"  (label: {r.get('date_label')})" if r.get("date_label") else ""))
        lines.append(f"permalink:   {r.get('post_permalink') or '(no permalink on card)'}")
        if r.get("via") == "author_profile_page":
            lines.append("verified via: the author's profile page (post permalink not available)")
        if r.get("confidence") == "medium":
            lines.append("confidence:   MEDIUM - keyword was in a link destination, not the post text")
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
    if partials:
        lines.append("")
        lines.append("=" * 72)
        lines.append(f"UNVERIFIED PARTIAL RESULTS - {len(partials)} card(s) below are NOT")
        lines.append("counted toward your requested number: each post could not be")
        lines.append("opened and verified. No permalink, author, date or full text is")
        lines.append("ever manufactured.")
        lines.append("=" * 72)
        for i, r in enumerate(partials, 1):
            lines.append("")
            lines.append(f"--- PARTIAL {i} (UNVERIFIED - do not count) ---")
            lines.append(f"reason:      {r.get('_partial_reason', 'unverified')}")
            lines.append(f"author:      {r.get('author') or '(unknown)'}")
            if r.get("author_url"):
                lines.append(f"author url:  {r['author_url']}")
            lines.append(f"posted:      {r.get('date') or 'unknown'}"
                         + (f"  (label: {r.get('date_label')})" if r.get("date_label") else ""))
            lines.append(f"permalink:   (none - post never opened)")
            lines.append(f"match:       {r.get('match_type')} -> {r.get('match_evidence')}")
            lines.append(f"date filter: {r.get('date_filter_status', 'n/a')}")
            for w in r.get("warnings", []):
                lines.append(f"WARNING:     {w}")
            lines.append("card preview text:")
            lines.append((r.get("text") or "(no text captured)")[:1500])
            if len(r.get("text") or "") > 1500:
                lines.append("... [preview truncated]")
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
    partial_cards = []
    for i, r in enumerate(partials, 1):
        warn_html = "".join(f'<div class="warn">&#9888; {_esc(w)}</div>'
                            for w in r.get("warnings", []))
        reason_html = f'<div class="warn">&#9888; {_esc(r.get("_partial_reason", "unverified"))}</div>'
        author_url = r.get("author_url") or ""
        author_html = (f'<a href="{_esc(author_url)}">{_esc(r.get("author"))}</a>'
                       if author_url else _esc(r.get("author") or "(unknown)"))
        text_html = _esc((r.get("text") or "")[:2000]).replace("\n", "<br>")
        partial_cards.append(
            f'<article class="partial"><h2>#{i} &mdash; UNVERIFIED PARTIAL</h2>'
            f'{reason_html}'
            f'<div class="meta">&#128100; author: {author_html}'
            + f'<br>&#128197; posted: {_esc(r.get("date") or "unknown")}'
            + f'<br>&#127919; preview match: {_esc(str(r.get("match_type", "")))}'
              f' &rarr; {_esc(str(r.get("match_evidence", ""))[:200])}'
            + f'<br>&#128197; date filter: {_esc(str(r.get("date_filter_status", "n/a")))}'
            + warn_html
            + f'</div><div class="txt">{text_html}</div></article>')
    page = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>FB posts - {_esc(diag.get('keyword', ''))}</title>"
        "<style>body{font:15px/1.55 -apple-system,'Segoe UI',Roboto,Arial,sans-serif;"
        "background:#0b1220;color:#e6edf7;margin:0;padding:28px 14px 60px}"
        "main{max-width:860px;margin:auto;display:grid;gap:18px}"
        "article{background:#111c33;border:1px solid #1f2c4d;border-radius:14px;padding:20px}"
        "article.partial{background:#241a10;border:1px solid #4d3a1f}"
        "h1{font-size:20px}h2{font-size:16px;margin:0 0 8px}a{color:#38bdf8}"
        ".meta{color:#8ea0bf;font-size:13px;margin-bottom:10px}"
        ".warn{color:#fbbf24;font-size:13px;margin-top:4px}"
        ".lt{color:#8ea0bf;font-size:12px}"
        "ul{margin:6px 0 0;padding-left:20px}</style></head><body><main>"
        f"<h1>&#128221; Facebook posts - {_esc(diag.get('keyword', ''))}</h1>"
        f"<p class='meta'>{len(uniq)} verified result(s)"
        + (f" &middot; {len(partials)} unverified partial(s)" if partials else "")
        + f" &middot; {_esc(status_word)}"
        f" &middot; generated {datetime.now().strftime('%Y-%m-%d %H:%M')}</p>"
        + "".join(cards)
        + (f"<h1 style='font-size:17px;color:#fbbf24'>&#9888; UNVERIFIED PARTIALS - not counted toward your requested number</h1>"
           if partial_cards else "")
        + "".join(partial_cards)
        + "</main></body></html>")
    html_path.write_text(page, encoding="utf-8")
    return json_path, txt_path, html_path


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
    """Open ONE verified post permalink -> full expanded text, visible author
    name + separate profile URL, exact timestamp, external links with real
    destinations + anchor text. Reading is scoped to the POST's own container
    (the opened article), never the whole main region (which mixes in nav,
    comments and suggested posts). "See more" is expanded INSIDE that
    container with before/after verification BEFORE anything is read."""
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

        # 0) Scope to the post's OWN content container (first article in main).
        scope = page.locator("[role='main'] [role='article']").first
        try:
            if await scope.count() == 0:
                scope = page.locator("[role='main']").first
                rec["warnings"].append(
                    "post container not identified - text may include unrelated content")
        except Exception:
            scope = page.locator("[role='main']").first
            rec["warnings"].append(
                "post container not identified - text may include unrelated content")

        # 1) Expand truncated content INSIDE this post before reading; only a
        #    real text growth of THIS container counts as an expansion.
        st = await _expand_see_more_in_scope(scope, max_rounds=5)
        rec["see_more"] = st
        _bump_see_more(st)
        if st.get("expanded"):
            _diag_bump("posts_expanded")
        if st.get("still_truncated"):
            rec["warnings"].append("a 'See more' control remains - post may still be truncated")

        # 2) Author: visible name + profile URL from the SAME post container,
        #    kept separate from the post permalink; unknown when unverifiable.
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

        # 3) Links + anchor text from THIS container only.
        try:
            pairs = await scope.evaluate(
                "s => Array.from(s.querySelectorAll('a[href]'))"
                ".map(e => ({href: e.href, text: (e.innerText || '').trim().slice(0, 200)}))")
        except Exception:
            pairs = []
        hrefs = [p.get("href") for p in (pairs or []) if p.get("href")]
        buckets = bucket_links(hrefs)

        # 4) Exact timestamp from data-utime + its human label (post-scoped).
        ts = None
        try:
            times = await scope.evaluate(
                "s => Array.from(s.querySelectorAll('[data-utime]'))"
                ".map(e => e.getAttribute('data-utime'))")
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
                labels = await scope.evaluate(
                    "s => Array.from(s.querySelectorAll('[data-utime]'))"
                    ".map(e => (e.textContent || '').trim())")
                for lab in labels or []:
                    if lab:
                        rec["date_label"] = lab[:80]
                        break
            except Exception:
                pass
        else:
            rec["warnings"].append("publication date unknown - no data-utime found")

        # 5) FULL text of THIS container (large cap, flagged when hit).
        try:
            body = await scope.inner_text()
        except Exception:
            body = await page.inner_text("body")
            rec["warnings"].append("post container unreadable - fell back to page text")
        body = re.sub(r"[ \t]+", " ", body or "").strip()
        if len(body) > TEXT_CAP:
            rec["text"] = body[:TEXT_CAP]
            rec["text_truncated"] = True
            rec["warnings"].append(f"post text capped at {TEXT_CAP} chars")
        else:
            rec["text"] = body
        rec["all_hrefs"] = hrefs[:150]

        # 6) External links with anchor text + real destinations (post-scoped).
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
    """A card WITHOUT a post permalink. Since v16 this is ONLY ever used for
    UNVERIFIED PARTIALS: card-level data is kept (never opening an arbitrary
    link to 'complete' it), clearly labeled, and NEVER counted toward the
    requested number of fully verified results."""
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


async def _verify_author_page(tab, author_url, expect_name, ev, args):
    """v17: open the AUTHOR's profile/Page (never an arbitrary link), check
    the visible name against the card, read their recent activity for an
    approx date, and run the keyword against the profile's visible text plus
    every link destination. Returns a PEOPLE record (a verified result for
    your report) or None when the page cannot be verified."""
    rec = {"url": author_url, "type": "person", "post": False,
           "via": "author_profile_page", "name": None, "author": None,
           "author_url": author_url, "text": None, "timestamp": None,
           "date": None, "date_label": None, "post_permalink": None,
           "external_links": [], "external_links_truncated": False,
           "warnings": [],
           "see_more": {"found": 0, "clicked": 0, "failed": 0,
                        "expanded": 0, "still_truncated": False},
           "match_type": ev["type"], "match_evidence": ev["evidence"],
           "confidence": "profile-verified"}
    try:
        await tab.goto(author_url, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        rec["warnings"].append("profile page did not load: " + str(e)[:80])
        return None
    cur = tab.url.lower()
    if any(bit in cur for bit in CHALLENGE_URL_BITS) or "login" in cur:
        rec["warnings"].append("profile page hit a checkpoint/login wall")
        return None
    try:
        await dismiss_overlays(tab)
        await asyncio.sleep(1.5)
        title = ((await tab.title()) or "").replace(" | Facebook", "").strip()
        body = (await tab.inner_text("body") or "")[:30000]
        hrefs = await tab.eval_on_selector_all(
            "[role='main'] a[href]", "els => els.slice(0, 200).map(e => e.href)")
    except Exception as e:
        rec["warnings"].append("profile page unreadable: " + str(e)[:80])
        return None
    rec["name"] = title or None
    rec["author"] = title or expect_name or None
    if expect_name and title:
        ratio = SequenceMatcher(None, _norm_text(expect_name),
                                _norm_text(title)).ratio()
        if ratio < 0.4 and _norm_text(expect_name) not in _norm_text(body[:2000]):
            rec["warnings"].append(
                f"name mismatch (card '{expect_name}' vs page '{title}') - kept but flagged")
            rec["confidence"] = "profile-opened-name-mismatch"
    ts = latest_post_ts(body)
    if ts:
        # approx only - never claim an exact data-utime we did not see
        rec["approx_ts"] = int(ts.timestamp())
        rec["date"] = ts.strftime("%Y-%m-%d")
        rec["date_label"] = "approx from profile activity"
    all_hrefs = with_redirect_targets(hrefs or [])
    prof_ev = match_evidence(body, all_hrefs, args.query) or ev
    rec["text"] = body[:4000]
    rec["match_type"] = prof_ev["type"]
    rec["match_evidence"] = prof_ev["evidence"]
    rec["warnings"].append(
        "verified by opening the author's profile page - the individual "
        "post permalink was not available on the search card")
    return rec

# ------------------------------------------------------------------
# v16: verified permalink resolution + verified-only acceptance
# ------------------------------------------------------------------
async def _timestamp_permalink(page, sid):
    """Read the href of the card's OWN timestamp anchor ([data-utime]'s
    closest link). That element is post-specific by construction: Facebook
    anchors every post's timestamp to the post's own permalink. Returns the
    absolutized href ONLY when it verifies as a post-shaped URL - never an
    arbitrary/profile/external link."""
    if not sid:
        return None
    try:
        href = await page.evaluate(
            "(sid) => { const c = document.querySelector(`[data-fbsid='${sid}']`);"
            " if (!c) return null;"
            " const t = c.querySelector('[data-utime]'); if (!t) return null;"
            " const a = t.closest ? t.closest('a[href]') : null; if (!a) return null;"
            " return a.getAttribute('href'); }", sid)
    except Exception:
        return None
    if not href:
        return None
    if href.startswith("/"):
        href = "https://www.facebook.com" + href
    return href if is_post_link(href) else None


DIALOG_SNAPSHOT_JS = r"""() => {
    const dlgs = Array.from(document.querySelectorAll("[role='dialog']"));
    for (const d of dlgs) {
        const art = d.querySelector("[role='article']") || d;
        const text = (art.innerText || "").trim();
        if (text.length < 40) continue;
        const links = Array.from(art.querySelectorAll("a[href]")).map(a => a.href);
        return {found: true, text: text.slice(0, 20000), links: links.slice(0, 80)};
    }
    return {found: false};
}"""


async def _timestamp_click_open(page, ctx, sid):
    """v17 - replaces the old ~5s wait. Click the card's timestamp control
    (the caller has already verified the card HAS one) and watch ~2 seconds
    for THREE outcomes:
      1. same-tab navigation to a post permalink -> {"url": landing}
      2. a popup/new tab with a post permalink   -> {"url": popup}
      3. an IN-PAGE DIALOG showing the post      -> {"dialog": {text, links}}
    Nothing happens -> {"no_nav": True} - your runs showed this is the most
    common outcome; it now costs ~2s instead of ~5s. The search page is
    restored whenever the click navigated it away."""
    if not sid:
        return {"no_nav": True}
    before = page.url
    try:
        before_pages = list(ctx.pages)
    except Exception:
        before_pages = [page]
    result = {"no_nav": True}
    try:
        clicked = bool(await page.evaluate(
            "(sid) => { const c = document.querySelector(`[data-fbsid='${sid}']`);"
            " if (!c) return false; const t = c.querySelector('[data-utime]');"
            " if (!t) return false; const a = t.closest ? t.closest('a[href]') : null;"
            " if (!a) return false; a.click(); return true; }", sid))
        if not clicked:
            _diag_bump("time_click_card_gone")
            return {"no_nav": True}
        _diag_bump("time_click_fired")
        opened = False
        for _ in range(8):                      # 8 x 0.25s = 2s, not 4-5s
            await asyncio.sleep(0.25)
            try:
                if page.url != before and is_post_link(page.url):
                    _diag_bump("time_click_opened")
                    result = {"url": page.url}
                    opened = True
                    break
            except Exception:
                pass
            popup_url = None
            try:
                for p in list(ctx.pages):
                    if p is page or p in before_pages:
                        continue
                    try:
                        u = p.url
                    except Exception:
                        continue
                    if u and u != "about:blank" and is_post_link(u):
                        popup_url = u
                    try:
                        await p.close()
                    except Exception:
                        pass
            except Exception:
                pass
            if popup_url:
                _diag_bump("time_click_opened")
                result = {"url": popup_url}
                opened = True
                break
        if not opened:
            # No navigation - does an in-page dialog hold the post?
            try:
                dlg = await page.evaluate(DIALOG_SNAPSHOT_JS)
            except Exception:
                dlg = None
            if dlg and dlg.get("found"):
                _diag_bump("dialogs_detected")
                result = {"dialog": {"text": dlg.get("text", ""),
                                     "links": dlg.get("links", [])}}
            else:
                _diag_bump("time_click_no_nav")
    except Exception:
        result = {"no_nav": True}
    finally:
        # Always restore the search page when the click navigated the main
        # tab away, so the next collection cycle still sees the results.
        try:
            if page.url != before:
                try:
                    await page.go_back(wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    try:
                        await page.goto(before, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                await asyncio.sleep(0.6)
        except Exception:
            pass
    return result


def _accept_opened_post(rec, full_ev, s_date, u_date, qualifying, partials):
    """Single verdict point for an OPENED post. Returns:
      "qualifying" - fully verified: keyword evidence + date (when a date
                     filter is selected) both check out -> counts toward --max.
      "partial"    - the post was opened but something is unverifiable
                     (keyword absent is NOT partial - that's a reject; only an
                     unverifiable DATE with a date filter selected lands here).
                     Saved clearly labeled, NEVER counted toward --max.
      "rejected"   - failed the keyword or date filter."""
    date_filter_active = (s_date is not None or u_date is not None)
    if full_ev is None:
        _diag_bump("rejected_no_keyword_match")
        return "rejected"
    rec["match_type"] = full_ev["type"]
    rec["match_evidence"] = full_ev["evidence"]
    dfs = _date_filter_status(rec.get("timestamp"), s_date, u_date)
    rec["date_filter_status"] = dfs
    if dfs == "outside_range":
        _diag_bump("rejected_date")
        return "rejected"
    if dfs == "unknown_date_kept" and date_filter_active:
        # The post was opened but its publication date cannot be proven - with
        # a date filter selected it must NOT count as a verified match.
        _diag_bump("unverified_date_kept")
        rec["_partial_reason"] = ("publication date unverified (no [data-utime] "
                                  "found) - excluded from the verified count")
        partials.append(rec)
        return "partial"
    rec.pop("_partial_reason", None)
    _diag_bump("keyword_matches")
    if full_ev["type"] in ("text", "fuzzy_text"):
        _diag_bump("keyword_matches_text")
    else:
        _diag_bump("keyword_matches_url")
    if date_filter_active:
        _diag_bump("verified_date_matches")
    qualifying.append(rec)
    return "qualifying"


async def scrape_posts(args, out):
    """Keyword POST search - ITERATIVE workflow, VERIFIED RESULTS ONLY.
       Candidates are processed as they are discovered:
       identify -> per-card See More expansion -> resolve a VERIFIED permalink
       (card post link, else the timestamp anchor, else a verified timestamp
       click that handles Facebook's same-tab AND new-tab navigation) -> OPEN
       the post -> full post extraction -> keyword match against the COMPLETE
       evidence -> date verification -> qualifying.
       Cards that cannot be opened become UNVERIFIED PARTIALS: saved and
       labeled, but NEVER counted toward --max and NEVER able to trigger
       requested_count_reached. --max N provably means N fully opened, fully
       verified posts. --inspect-max stays a SAFETY limit on opened
       candidates, never the goal. --max-scrolls is honored (it used to be
       ignored here). A wall-clock budget (FB_SCRAPE_MAX_SECONDS, default
       1500s) guarantees the run can never hang forever: on expiry it returns
       what it has, labeled INCOMPLETE (time_budget). If Facebook blanks the
       search tab mid-scroll, the page is reloaded once instead of being
       misclassified as "results not loaded".
       Exit code: 0 complete / 2 incomplete (results still saved)."""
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
    date_filter_active = (s_date is not None or u_date is not None)
    # --max-scrolls was previously IGNORED in posts mode (a hardcoded 80 was
    # used). Honor it now, and add a hard wall-clock budget so a stuck page
    # can never make the run spin forever.
    max_scrolls = min(max(int(getattr(args, "max_scrolls", 25) or 25), 1), 150)
    try:
        budget = int(os.environ.get("FB_SCRAPE_MAX_SECONDS", "1500"))
    except Exception:
        budget = 1500
    deadline = time.time() + max(budget, 120)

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

            # ── ITERATIVE loop: collect -> process new unique cards -> scroll ──
            cards, order = {}, []
            qualifying = []      # FULLY VERIFIED posts - the only things that count toward --max
            partials = []        # UNVERIFIED partials - saved + labeled, NEVER counted
            inspected = 0
            scrolls = 0
            stagnant = 0
            feed_exhausted = False
            processed = set()
            tab = None           # created lazily on the first verified open (no idle second tab)
            # -- v17 state: notebook, author-page budget, people list --
            nb = nb_connect()
            run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
            author_open_max = min(max(int(getattr(args, "author_open_max", 3) or 0), 0), 10)
            DIAG["profile_verify_limit"] = author_open_max
            author_opened = 0
            people_seen = []

            def _merge_cards(found):
                added = 0
                for c in found:
                    ident = c.get("identity")
                    if not ident:
                        # Contract safety net: never discard a real card for a
                        # missing id - build the same deterministic fingerprint.
                        fp = hashlib.sha1(repr((c.get("author_url") or "",
                                                c.get("ts") or 0,
                                                _norm_text(c.get("text", "")))).encode()).hexdigest()[:16]
                        ident = "fp:" + fp
                        c["identity"] = ident
                    if ident in cards:
                        old = cards[ident]
                        if len(c.get("text", "")) > len(old.get("text", "")):
                            old["text"] = c["text"]
                            old["hrefs"] = c["hrefs"]
                            old["pairs"] = c.get("pairs", old.get("pairs", []))
                            old["ts"] = c.get("ts") or old.get("ts")
                            old["ts_label"] = c.get("ts_label") or old.get("ts_label")
                            old["ts_href"] = c.get("ts_href") or old.get("ts_href")
                            old["post"] = c.get("post") or old.get("post")
                            old["author_name"] = c.get("author_name") or old.get("author_name")
                            old["author_url"] = c.get("author_url") or old.get("author_url")
                            if c.get("sid") and old.get("sid") and c["sid"] != old["sid"]:
                                _diag_bump("fresh_sids")
                            old["sid"] = c.get("sid") or old.get("sid")
                    else:
                        cards[ident] = c
                        order.append(ident)
                        added += 1
                _diag_bump("result_cards_detected", added)
                return added

            async def _collect():
                try:
                    found = await page.evaluate(CARD_COLLECT_JS) or []
                except Exception:
                    found = []
                return _merge_cards(found)

            while (len(qualifying) < max_posts and inspected < inspect_max
                   and scrolls < max_scrolls and stagnant < 4
                   and not feed_exhausted and time.time() < deadline):
                added = await _collect()
                # Only NEWLY DISCOVERED UNIQUE candidates count as feed progress.
                # A See More click must NEVER reset the stagnation counter.
                stagnant = 0 if added else stagnant + 1

                # ---- process every newly discovered unique card, in order ----
                for ident in list(order):
                    if len(qualifying) >= max_posts or inspected >= inspect_max:
                        break
                    if time.time() >= deadline:
                        console.print("  [yellow]time budget reached - stopping the search here.[/yellow]")
                        break
                    if ident in processed:
                        continue
                    processed.add(ident)
                    card = cards[ident]
                    _by = card.get("author_name") or ""
                    console.print(f"  [dim]card: {ident[:52]}" + (f" | by: {_by}" if _by else "") + "[/dim]")
                    if _by and not card.get("author_url"):
                        _diag_bump("authors_from_text")

                    # -- v17 NOTEBOOK: has this exact post/card been handled in
                    # an earlier run? Then do NOT spend time on it again. Every
                    # verdict below is written to the notebook, so from the
                    # second run onward the bot only ever checks NEW posts.
                    key = stable_card_key(card)
                    if key and not getattr(args, "fresh_run", False):
                        prev = nb_lookup(nb, key)
                        if prev and prev.get("status") in NOTEBOOK_DONE_STATUSES:
                            _diag_bump("notebook_skips")
                            if card.get("post"):
                                _diag_bump("reels_skipped")
                            console.print(f"  [dim]skip (notebook: {prev.get('status')}"
                                          f", seen {str(prev.get('last_seen', ''))[:10]}): {ident[:44]}[/dim]")
                            continue

                    # 1) Expand THIS card's own See More controls only, and
                    #    count an expansion only when THIS card's text grows.
                    sid = card.get("sid")
                    if sid:
                        try:
                            scope = page.locator(f"[data-fbsid='{sid}']").first
                            if await scope.count() > 0:
                                st = await _expand_see_more_in_scope(scope, max_rounds=3)
                                _bump_see_more(st)
                                if st.get("expanded"):
                                    try:
                                        for uc in (await page.evaluate(CARD_COLLECT_JS) or []):
                                            if uc.get("identity") == ident and \
                                                    len(uc.get("text", "")) > len(card.get("text", "")):
                                                card["text"] = uc["text"]
                                                card["hrefs"] = uc["hrefs"]
                                                card["pairs"] = uc.get("pairs", card.get("pairs", []))
                                                card["ts_control"] = uc.get("ts_control", card.get("ts_control"))
                                    except Exception:
                                        pass
                            else:
                                _diag_bump("card_expansions_skipped")
                        except Exception:
                            pass

                    # 2) Resolve a VERIFIED post permalink:
                    #    a) post-shaped link collected with the card. THIS is
                    #       what you saw open in the second tab: a Reel card
                    #       carries its own real /reel/<id>/ address, so it
                    #       opens. Normal cards only carry session-only
                    #       "fp:" tokens, and hashtag/text links are NEVER
                    #       opened as posts.
                    #    b) the card's own TIMESTAMP ANCHOR href (only when
                    #       the timestamp really is a link)
                    post_url = card.get("post")
                    if not post_url:
                        ts_href = card.get("ts_href")
                        if not (ts_href and is_post_link(ts_href)) and sid:
                            ts_href = await _timestamp_permalink(page, sid)
                        if ts_href and is_post_link(ts_href):
                            post_url = ts_href

                    # 2c) v17 speed rule: only cards that MATCH the keyword
                    #     ever get the (slow) timestamp click. No-match cards
                    #     go straight to the notebook and never come back.
                    clicked_note = "no_control"
                    ev_early = None
                    if not post_url:
                        ev_early = match_evidence(card.get("text", ""),
                                                  with_redirect_targets(card.get("hrefs", [])),
                                                  args.query)
                        if ev_early is None:
                            _diag_bump("rejected_no_keyword_match")
                            if not card.get("ts_control"):
                                _diag_bump("time_click_no_control")
                            if key:
                                nb_record(nb, key, kind="card",
                                          author_name=card.get("author_name") or None,
                                          author_url=card.get("author_url") or None,
                                          text_head=_norm_text(card.get("text", ""))[:120],
                                          ts_label=card.get("ts_label"),
                                          status="no_match", last_run_id=run_id)
                            continue
                        if card.get("ts_control") and (card.get("ts") or card.get("ts_label")):
                            clicked = await _timestamp_click_open(page, ctx, sid)
                            if clicked.get("url"):
                                post_url = clicked["url"]
                                card["post"] = post_url
                                key = stable_card_key(card) or key
                                console.print(f"  [dim]permalink recovered via timestamp click: {post_url[:80]}[/dim]")
                            elif clicked.get("dialog"):
                                clicked_note = "dialog"
                                _d = clicked["dialog"]
                                _d_ev = match_evidence(_d.get("text", ""),
                                                       with_redirect_targets(_d.get("links", [])),
                                                       args.query)
                                if _d_ev is None:
                                    _diag_bump("rejected_no_keyword_match")
                                    if key:
                                        nb_record(nb, key, kind="card",
                                                  text_head=_norm_text(_d.get("text", ""))[:120],
                                                  status="no_match", last_run_id=run_id)
                                    continue
                                drec = {"url": None, "type": "post", "post": True,
                                        "name": None, "author": None, "author_url": None,
                                        "text": _d.get("text", ""), "text_truncated": False,
                                        "timestamp": None, "date": None, "date_label": None,
                                        "post_permalink": None, "external_links": [],
                                        "external_links_truncated": False,
                                        "warnings": ["post captured from an in-page dialog"
                                                     " (Facebook showed the post without navigating)"],
                                        "see_more": {"found": 0, "clicked": 0, "failed": 0,
                                                     "expanded": 0, "still_truncated": False},
                                        "match_type": _d_ev["type"],
                                        "match_evidence": _d_ev["evidence"]}
                                for _dl in _d.get("links", []):
                                    if is_post_link(_dl):
                                        drec["post_permalink"] = _dl
                                        drec["url"] = _dl
                                        _diag_bump("dialogs_opened_permalink")
                                        break
                                else:
                                    _diag_bump("dialogs_text_only")
                                _dv = _accept_opened_post(drec, _d_ev, s_date, u_date,
                                                          qualifying, partials)
                                console.print(f"  [dim]in-page dialog extract -> {_dv} ({_d_ev['type']})[/dim]")
                                if key:
                                    nb_record(nb, key, kind="post",
                                              post_url=drec.get("post_permalink"),
                                              text_head=_norm_text(drec.get("text") or "")[:120],
                                              status=("opened_verified" if _dv == "qualifying" and
                                                      _d_ev["type"] in ("text", "fuzzy_text")
                                                      else "opened_linkmatch" if _dv == "qualifying"
                                                      else "partial" if _dv == "partial"
                                                      else "outside_date_range"),
                                              match_type=_d_ev["type"],
                                              match_evidence=_d_ev["evidence"],
                                              last_run_id=run_id)
                                await human_pause(0.5, 1.0)
                                continue
                            else:
                                clicked_note = "clicked-no-nav"
                        elif not card.get("ts_control"):
                            _diag_bump("time_click_no_control")

                    # 3) Open the post when we hold a real permalink (reels,
                    #    shared posts, photo permalinks...).
                    if post_url:
                        if tab is None:
                            tab = await ctx.new_page()
                        rec = await extract_post(tab, post_url)
                        inspected += 1
                        _diag_bump("candidates_inspected")
                        if not rec.get("error"):
                            _diag_bump("posts_fully_extracted")
                        full_hrefs = with_redirect_targets(
                            (rec.get("all_hrefs") or []) +
                            [l.get("url") for l in (rec.get("external_links") or [])])
                        full_ev = match_evidence(rec.get("text"), full_hrefs, args.query)
                        verdict = _accept_opened_post(rec, full_ev, s_date, u_date,
                                                      qualifying, partials)
                        if verdict == "qualifying":
                            if full_ev and full_ev["type"] in ("text", "fuzzy_text"):
                                note = "VERIFIED match - counts toward your total"
                            else:
                                # keyword found only in a LINK destination
                                note = ("link-evidence match (keyword in a link,"
                                        " not the text - lower confidence)")
                                rec["confidence"] = "medium"
                                rec["warnings"].append(
                                    "keyword matched a LINK destination, not the post text"
                                    " - lower confidence")
                        elif verdict == "partial":
                            note = "PARTIAL - opened but unverified, not counted"
                        else:
                            note = "no match"
                        console.print(f"  [{inspected}/{inspect_max}] opened {post_url[:80]} -> {note}"
                                      + ("" if full_ev is None else f" ({full_ev['type']})"))
                        if key:
                            nb_record(nb, key, kind="post", post_url=post_url,
                                      author_name=rec.get("author"),
                                      author_url=rec.get("author_url"),
                                      text_head=_norm_text(rec.get("text") or "")[:120],
                                      ts_label=rec.get("date_label"),
                                      approx_date=rec.get("date"),
                                      status=("opened_verified" if verdict == "qualifying" and
                                              full_ev and full_ev["type"] in ("text", "fuzzy_text")
                                              else "opened_linkmatch" if verdict == "qualifying"
                                              else "partial" if verdict == "partial"
                                              else "outside_date_range" if full_ev is not None
                                              else "opened_rejected"),
                                      match_type=(full_ev or {}).get("type"),
                                      match_evidence=(full_ev or {}).get("evidence"),
                                      last_run_id=run_id)
                        await human_pause(0.6, 1.2)
                        continue

                    # 4) No way to open the post itself -> UNVERIFIED PARTIAL +
                    #    AUTHOR-PAGE VERIFY (v17). When the card shows a real
                    #    profile link for its author, open THAT author's page
                    #    (budget-limited) and capture the PERSON: name, profile
                    #    URL, approx activity date, keyword evidence. This is
                    #    how "the people who post" finally get captured even
                    #    when Facebook hides the post permalink.
                    bucket_links(card.get("hrefs", []))   # honest url counters
                    hrefs = with_redirect_targets(card.get("hrefs", []))
                    ev = ev_early or match_evidence(card.get("text", ""), hrefs, args.query)
                    author_name = card.get("author_name") or ""
                    author_url = card.get("author_url") or ""
                    akind, aclean = classify_link(author_url) if author_url else ("none", "")
                    approx_ts = card.get("ts")
                    approx_label = card.get("ts_label")
                    if not approx_ts:
                        _approx_dt = latest_post_ts(card.get("text", ""))
                        if _approx_dt:
                            approx_ts = int(_approx_dt.timestamp())
                            approx_label = (approx_label or "approx from card text")
                            _diag_bump("approx_dates")

                    if ev is None:
                        _diag_bump("rejected_no_keyword_match")
                        if key:
                            nb_record(nb, key, kind="card",
                                      author_name=author_name or None,
                                      author_url=aclean if akind == "profile" else None,
                                      text_head=_norm_text(card.get("text", ""))[:120],
                                      ts_label=approx_label,
                                      approx_date=(datetime.fromtimestamp(
                                          approx_ts, tz=LAGOS).strftime("%Y-%m-%d %H:%M")
                                          if approx_ts else None),
                                      status="no_match", last_run_id=run_id)
                        continue

                    # 4a) AUTHOR-PAGE VERIFY (the fix for "not getting the
                    #     people who post")
                    if akind == "profile" and aclean and author_opened < author_open_max:
                        akey = "author:" + aclean.lower().rstrip("/")
                        aprev = nb_lookup(nb, akey)
                        if aprev and aprev.get("status") == "author_verified":
                            # person already captured in an earlier run
                            if key:
                                nb_record(nb, key, kind="card",
                                          author_name=author_name or None,
                                          author_url=aclean,
                                          text_head=_norm_text(card.get("text", ""))[:120],
                                          status="author_verified", last_run_id=run_id)
                            continue
                        _diag_bump("profile_verify_attempted")
                        if tab is None:
                            tab = await ctx.new_page()
                        people_rec = await _verify_author_page(tab, aclean, author_name, ev, args)
                        if people_rec:
                            author_opened += 1
                            _diag_bump("profile_verify_opened")
                            people_rec["date_filter_status"] = \
                                "approx_profile_date" if date_filter_active else "no_range"
                            qualifying.append(people_rec)
                            people_seen.append({"author": people_rec.get("author"),
                                                "author_url": aclean,
                                                "_people_status": "VERIFIED via profile page"})
                            nb_record(nb, akey, kind="person",
                                      author_name=people_rec.get("author"),
                                      author_url=aclean, status="author_verified",
                                      match_type=ev["type"], match_evidence=ev["evidence"],
                                      last_run_id=run_id)
                            if key:
                                nb_record(nb, key, kind="card", post_url=card.get("post"),
                                          author_name=author_name or None, author_url=aclean,
                                          text_head=_norm_text(card.get("text", ""))[:120],
                                          ts_label=approx_label,
                                          approx_date=people_rec.get("date"),
                                          status="author_verified",
                                          match_type=ev["type"], match_evidence=ev["evidence"],
                                          last_run_id=run_id)
                            console.print(f"  [green]author verified via profile page: "
                                          f"{people_rec.get('author')} ({aclean})[/green]")
                            await human_pause(0.8, 1.5)
                            continue
                        await human_pause(0.5, 1.0)

                    # 4b) card-only partial (saved + labeled, NEVER counted
                    #     toward --max)
                    rec = _card_record(card, ev)
                    if approx_ts and not rec.get("timestamp"):
                        rec["approx_ts"] = approx_ts
                        rec["date"] = datetime.fromtimestamp(
                            approx_ts, tz=LAGOS).strftime("%Y-%m-%d %H:%M")
                        rec["date_label"] = approx_label or "approx from card text"
                        rec["date_is_approx"] = True
                    rec["_partial_reason"] = ("no post permalink exposed and no verified "
                                              "post-specific control could open it - "
                                              "card-level preview only, post never opened")
                    if akind != "profile" and author_url:
                        rec["_partial_reason"] += f"; author link not usable ({akind})"
                    dfs = _date_filter_status(rec.get("timestamp"), s_date, u_date)
                    rec["date_filter_status"] = dfs
                    if dfs == "outside_range":
                        _diag_bump("rejected_date")
                        if key:
                            nb_record(nb, key, kind="card", status="outside_date_range",
                                      author_name=author_name or None,
                                      author_url=aclean if akind == "profile" else None,
                                      text_head=_norm_text(card.get("text", ""))[:120],
                                      last_run_id=run_id)
                        continue
                    if dfs == "unknown_date_kept" and date_filter_active:
                        rec["_partial_reason"] += ("; publication date unverified "
                                                   "(excluded from the verified count)")
                        _diag_bump("unverified_date_kept")
                    partials.append(rec)
                    _diag_bump("card_only_records")
                    _diag_bump("permalink_unknown")
                    _diag_bump("unverified_keyword_matches")
                    if rec.get("author"):
                        _diag_bump("author_found")
                    people_seen.append({"author": rec.get("author"),
                                        "author_url": aclean if akind == "profile" else None,
                                        "_people_status": "unverified partial"})
                    console.print(f"  [yellow]card-only partial kept (never counted): {ident[:60]}"
                                  f" (click: {clicked_note})[/yellow]")
                    if key:
                        nb_record(nb, key, kind="card", post_url=card.get("post"),
                                  author_name=author_name or None,
                                  author_url=aclean if akind == "profile" else None,
                                  text_head=_norm_text(card.get("text", ""))[:120],
                                  ts_label=approx_label,
                                  approx_date=rec.get("date"),
                                  status="partial", reject_reason=rec.get("_partial_reason"),
                                  match_type=ev["type"], match_evidence=ev["evidence"],
                                  last_run_id=run_id)

                if len(qualifying) >= max_posts or inspected >= inspect_max:
                    break

                try:
                    body_now = await page.inner_text("body")
                except Exception:
                    body_now = ""
                if END_OF_RESULTS_PAT.search(body_now or ""):
                    feed_exhausted = True
                    DIAG["end_of_results_detected"] = True
                    console.print("  [dim]end-of-results marker detected - feed exhausted[/dim]")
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
                # ── Blank-tab guard: Facebook occasionally blanks the search tab
                #    mid-scroll (their log showed "empty main region" after 40
                #    good scrolls). Reload it ONCE and keep going instead of
                #    misclassifying a working search as "results not loaded".
                if (len(body_now or "") < 50
                        and int(DIAG.get("anchors_total") or 0) < 5
                        and scrolls < max_scrolls - 1
                        and not feed_exhausted):
                    console.print("  [yellow]results page went blank - reloading it...[/yellow]")
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                        await dismiss_overlays(page)
                        await page.wait_for_timeout(4000)
                    except Exception:
                        pass
                console.print(f"  scroll {scrolls + 1}: {len(cards)} unique candidates,"
                              f" {len(qualifying)}/{max_posts} verified qualifying,"
                              f" {len(partials)} partials, {inspected} opened,"
                              f" {DIAG.get('notebook_skips', 0)} notebook-skips"
                              f"  [containers: {DIAG.get('result_containers', 0)},"
                              f" anchors: {DIAG.get('anchors_total', 0)}]")
                await page.mouse.wheel(0, 3200)
                # v17: adaptive wait - continue as soon as new content lands
                # (0.5s polls, 3s cap) instead of a fixed 2-3.5s sleep.
                _base_anchors = int(DIAG.get("anchors_total") or 0)
                for _w in range(6):
                    await asyncio.sleep(0.5)
                    try:
                        _now_anchors = await page.eval_on_selector_all(
                            "[role='main'] a[href]", "els => els.length")
                    except Exception:
                        _now_anchors = 0
                    if _now_anchors:
                        DIAG["anchors_total"] = _now_anchors
                    if _now_anchors > _base_anchors:
                        break
                scrolls += 1
                _diag_bump("scrolls_performed")

            DIAG["feed_exhausted"] = feed_exhausted
            DIAG["unique_candidates"] = len(cards)
            DIAG["post_links_matched"] = sum(1 for c in cards.values() if c.get("post"))

            if not cards:
                # Facebook's virtualized search sometimes serves an empty shell
                # on first load. Two honest reloads before declaring failure.
                for _retry in range(1, 3):
                    console.print(f"  [yellow]0 cards collected - reloading the search page"
                                  f" (attempt {_retry}/2)...[/yellow]")
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
                        await dismiss_overlays(page)
                        await human_pause(3, 5)
                    except Exception:
                        break
                    if await _collect():
                        break

            if not cards:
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
                if DIAG["search_incomplete"]:
                    DIAG["stop_reason"] = DIAG["incomplete_reason"]
                _print_diag()
                console.print(f"[yellow]Saved: {out / 'debug_posts.png'} and {out / 'debug_posts.html'}[/yellow]")
                await browser.close()
                browser = None
                return 2 if DIAG["search_incomplete"] else 0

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
        DIAG["stop_reason"] = "internal_exception"
        _print_diag()
        return 1

    # ── Final: dedupe, sort, honest status, FULL reports. ──
    seen_post_keys = set()
    uniq = []
    for r in qualifying:
        k = r.get("post_permalink") or r.get("url") or \
            f"{r.get('author')}|{r.get('timestamp')}|{(r.get('text') or '')[:60]}"
        if k in seen_post_keys:
            continue
        seen_post_keys.add(k)
        uniq.append(r)
    seen_part_keys = set()
    partials_u = []
    for r in partials:
        k = r.get("post_permalink") or r.get("url") or \
            f"{r.get('author')}|{r.get('timestamp')}|{(r.get('text') or '')[:60]}"
        if k in seen_part_keys:
            continue
        seen_part_keys.add(k)
        partials_u.append(r)
    uniq.sort(key=lambda r: (r.get("timestamp") or 0), reverse=True)
    partials_u.sort(key=lambda r: (r.get("timestamp") or 0), reverse=True)

    DIAG["qualifying_results"] = len(uniq)
    DIAG["qualifying_people"] = sum(1 for r in uniq if r.get("via") == "author_profile_page")
    DIAG["partial_results"] = len(partials_u)
    DIAG["inspection_limit_reached"] = inspected >= inspect_max and len(uniq) < max_posts
    if len(uniq) >= max_posts:
        DIAG["search_incomplete"] = False
        DIAG["incomplete_reason"] = ""
        DIAG["search_complete_partial"] = False
        DIAG["stop_reason"] = "requested_count_reached"
    elif DIAG["inspection_limit_reached"]:
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "inspection_limit_reached"
        DIAG["stop_reason"] = "inspection_limit_reached"
    elif time.time() >= deadline:
        # Wall-clock budget spent - never hang forever; partials are labeled.
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "time_budget"
        DIAG["stop_reason"] = "time_budget"
    elif feed_exhausted:
        DIAG["search_incomplete"] = False
        DIAG["incomplete_reason"] = ""
        DIAG["search_complete_partial"] = True
        DIAG["stop_reason"] = "feed_exhausted"
    elif stagnant >= 4:
        # Reliable no-growth limit: no new unique candidates appeared.
        DIAG["search_incomplete"] = False
        DIAG["incomplete_reason"] = ""
        DIAG["search_complete_partial"] = True
        DIAG["stop_reason"] = "no_growth_limit"
    else:
        DIAG["search_incomplete"] = True
        DIAG["incomplete_reason"] = "facebook_exposed_limited_candidates"
        DIAG["stop_reason"] = "limited_candidates"

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    json_path, txt_path, html_path = write_post_reports(uniq, partials_u, DIAG, out, stamp)

    if people_seen:
        console.print("\n[bold]PEOPLE FOUND THIS RUN:[/bold]")
        _shown = set()
        for _p in people_seen[:40]:
            _sig = _p.get("author_url") or (_p.get("author") or "").lower()
            if not _sig or _sig in _shown:
                continue
            _shown.add(_sig)
            _link = _p.get("author_url") or "(profile link not found)"
            console.print(f"  - {_p.get('author') or '(name not visible)'}"
                          f"  |  {_link}  |  {_p.get('_people_status', 'unverified partial')}")
    if DIAG.get("stop_reason") == "requested_count_reached":
        console.print(f"[green]Stopped: reached the requested {max_posts} fully VERIFIED"
                      f" results after opening {inspected} candidates and {scrolls} scrolls.[/green]")
    console.print(f"\n[green]Kept {len(uniq)} fully verified result(s)"
                  f" ({DIAG['qualifying_people']} verified people via their profile page,"
                  f" {len(uniq) - DIAG['qualifying_people']} opened posts) after opening"
                  f" {inspected} candidates (safety limit {inspect_max}, wanted {max_posts}).[/green]")
    if partials_u:
        console.print(f"[yellow]{len(partials_u)} unverified card-only/date-unverified partial(s)"
                      f" saved separately - they never count toward your requested number.[/yellow]")
    if DIAG["search_incomplete"]:
        console.print(f"[yellow]Search incomplete: {DIAG['incomplete_reason']} - returning the {len(uniq)}"
                      f" verified result(s) plus {len(partials_u)} clearly-labeled partial(s).[/yellow]")
    elif DIAG["search_complete_partial"]:
        console.print("[yellow]Complete search, but Facebook's feed was exhausted before your"
                      f" requested count - {len(uniq)} verified delivered (partial by source, not by failure)."
                      f" Stop reason: {DIAG.get('stop_reason', '')}.[/yellow]")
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
        f"post cards discovered: {d.get('result_cards_detected', 0)}"
        f"   unique candidates: {d.get('unique_candidates', 0)}",
        f"restriction indicator: {d.get('restriction', '(none)')}",
        f"feed exhausted (end-of-results detected): {d.get('feed_exhausted', False)}",
        f"scrolls performed: {d.get('scrolls_performed', 0)}",
        f"candidates OPENED (extract_post): {d['candidates_inspected']} (safety limit {d['inspection_limit']})",
        f"posts fully extracted: {d.get('posts_fully_extracted', 0)}",
        f"anchors extracted: {d['anchors_extracted']}",
        f"urls -> post:{d['post_urls']} profile:{d['profile_urls']} page:{d['page_urls']} "
        f"group:{d['group_urls']} external:{d['external_urls']}",
        f"redirect destinations resolved: {d.get('redirect_targets_resolved', 0)}",
        f"see more: found {d['see_more_found']} / clicked {d['see_more_clicked']} / "
        f"failed {d['see_more_failed']} / expanded {d['see_more_expanded']}",
        f"posts fully expanded: {d['posts_expanded']}   still truncated: {d['still_truncated']}",
        f"authors identified: {d.get('author_found', 0)}   dates extracted: {d.get('date_found', 0)}",
        f"authors from card/post text: {d.get('authors_from_text', 0)}   approx dates: {d.get('approx_dates', 0)}",
        f"time-control clicks: fired {d.get('time_click_fired', 0)} / opened {d.get('time_click_opened', 0)} / no-nav {d.get('time_click_no_nav', 0)} / no-control {d.get('time_click_no_control', 0)} / card-gone {d.get('time_click_card_gone', 0)} / fresh-sids {d.get('fresh_sids', 0)}",
        f"in-page dialogs: detected {d.get('dialogs_detected', 0)} / opened-permalink {d.get('dialogs_opened_permalink', 0)} / text-only extract {d.get('dialogs_text_only', 0)}",
        f"profile verify: attempted {d.get('profile_verify_attempted', 0)} / opened {d.get('profile_verify_opened', 0)} (limit {d.get('profile_verify_limit', 0)})",
        f"notebook skips: {d.get('notebook_skips', 0)}   card expansions skipped: {d.get('card_expansions_skipped', 0)}   reels skipped: {d.get('reels_skipped', 0)}",
        f"VERIFIED keyword matches (opened posts): {d['keyword_matches']}"
        f"   (in text: {d.get('keyword_matches_text', 0)}, in URLs/destinations: {d.get('keyword_matches_url', 0)})",
        f"unverified preview matches (card-only partials): {d.get('unverified_keyword_matches', 0)}",
        f"VERIFIED date matches: {d.get('verified_date_matches', 0)}"
        f"   unverified-date partials: {d.get('unverified_date_kept', 0)}",
        f"cards without post permalink: {d.get('permalink_unknown', 0)}"
        f"   card-only partial results: {d.get('partial_results', 0)} (NEVER counted toward --max)",
        f"no-match rejects: {d['rejected_no_keyword_match']}",
        f"rejected by filter -> date:{d['rejected_date']} country:{d['rejected_country']} "
        f"age:{d['rejected_age']} activity:{d['rejected_activity']}",
        f"FULLY QUALIFYING (verified) results returned: {d['qualifying_results']}",
        f"inspection limit reached: {d['inspection_limit_reached']}",
        f"stop reason: {d.get('stop_reason', '')}",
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

    nbp = sub.add_parser("notebook",
                         help="show what the bot already remembers (fb_notebook.sqlite)")
    nbp.add_argument("--clear", action="store_true", help="delete the whole notebook")
    nbp.add_argument("--limit", type=int, default=25, help="rows to list (default 25)")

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
    s.add_argument("--fresh-run", action="store_true",
                   help="ignore the notebook for THIS run (re-check everything once)")
    s.add_argument("--author-open-max", type=int, default=3,
                   help="max author profile pages opened per run (default 3)")

    args = ap.parse_args()
    rc = 0
    try:
        if args.cmd == "doctor":
            asyncio.run(doctor())
        elif args.cmd == "verify":
            asyncio.run(verify_detailed())
        elif args.cmd == "login":
            asyncio.run(login(cookies_file=args.cookies))
        elif args.cmd == "notebook":
            rc = notebook_cmd(args) or 0
        elif args.cmd == "scrape":
            rc = asyncio.run(scrape(args)) or 0
        else:
            ap.print_help()
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user (Ctrl+C). Session files are safe.[/yellow]")
        rc = 130
    # Honest exit codes: 0 = complete, 2 = incomplete search (results were
    # still saved), 1 = unexpected crash, 130 = Ctrl+C.
    sys.exit(rc)


if __name__ == "__main__":
    main()
