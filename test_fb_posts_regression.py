"""Regression tests for the v16 fb_scraper.py posts-pipeline fix.

Reproduces the exact failure reported from commit a3b9a90:
    --query myshopify.com --type posts --max 2 --inspect-max 10
    --max-scrolls 5 --active-within 1
    -> 14 cards discovered, 0 posts opened, 2 card-level matches
    -> OLD code: stop_reason=requested_count_reached, 2 "qualifying" results.
    -> NEW code: those 2 matches are UNVERIFIED PARTIALS, qualifying == 0,
       and the search does NOT stop as if the count had been reached.

Run:  python test_fb_posts_regression.py
No browser, network or real Facebook session needed - Playwright/rich are
stubbed and scrape_posts() is executed end-to-end against a FakePage whose
evaluate() replays scripted search-result DOM.
"""
import asyncio, json, os, sys, types
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---- stub playwright + rich so fb_scraper imports without a browser ----
_rich = types.ModuleType("rich"); _rc = types.ModuleType("rich.console")
class _Console:
    def print(self, *a, **k): pass
_rc.Console = _Console; _rich.console = _rc
sys.modules["rich"] = _rich; sys.modules["rich.console"] = _rc
_pw = types.ModuleType("playwright"); _pa = types.ModuleType("playwright.async_api")
class _AsyncPW: pass
_pa.async_playwright = lambda: _AsyncPW()
_pw.async_api = _pa
sys.modules["playwright"] = _pw; sys.modules["playwright.async_api"] = _pa

import fb_scraper as fs

LAGOS = ZoneInfo("Africa/Lagos")
NOW_TS = int(datetime.now(LAGOS).timestamp())
FAILED = []
def check(name, cond, extra=""):
    if cond:
        print(f"PASS  {name}")
    else:
        FAILED.append(name); print(f"FAIL  {name} {extra}")

DIAG_DEFAULTS = dict(fs.DIAG)


# =====================================================================
# 1. Pure-function checks: URL shapes + verdict logic
# =====================================================================
check("story.php permalink recognized",
      fs.is_post_link("https://www.facebook.com/story.php?story_fbid=123456789&id=6159000000000000"))
check("story.php with tracking params",
      fs.is_post_link("https://www.facebook.com/story.php?story_fbid=123&id=456&__tn__=%2CO%2CP-R"))
check("reel link recognized",
      fs.is_post_link("https://www.facebook.com/reel/123456789"))
check("story_fbid param on any fb path",
      fs.is_post_link("https://www.facebook.com/permalink.php?id=1&story_fbid=99"))
check("non-facebook story_fbid NOT a post",
      not fs.is_post_link("https://evil.example.com/?story_fbid=123"))
check("CARD_COLLECT_JS handles story.php", "/story\\.php" in fs.CARD_COLLECT_JS)
check("CARD_COLLECT_JS collects the timestamp anchor href", "ts_href" in fs.CARD_COLLECT_JS)
check("timestamp anchor is preferred source (comment)",
      "timestamp anchor is the post" in fs.CARD_COLLECT_JS)
check("unknown-date status retained for reporting",
      fs._date_filter_status(None, date(2026, 12, 1), None) == "unknown_date_kept")


def _fresh_diag():
    fs.DIAG.clear()
    fs.DIAG.update(dict(DIAG_DEFAULTS))


def _unit_verdicts():
    _fresh_diag()
    q, p = [], []
    # opened post, no keyword evidence -> rejected
    r = {"timestamp": NOW_TS, "text": "unrelated"}
    v = fs._accept_opened_post(r, None, date(2026, 12, 1), None, q, p)
    check("opened post w/o keyword -> rejected", v == "rejected" and not q and not p)
    # opened post, keyword ok, timestamp inside range -> qualifying
    r = {"timestamp": NOW_TS, "text": "myshopify.com store"}
    ev = {"type": "text", "evidence": "myshopify.com"}
    v = fs._accept_opened_post(r, ev, date(2026, 12, 1), None, q, p)
    check("opened post, verified date -> qualifying + counters",
          v == "qualifying" and len(q) == 1 and fs.DIAG["verified_date_matches"] == 1)
    # opened post, keyword ok, NO timestamp while a filter is on -> PARTIAL, not qualifying
    r = {"timestamp": None, "text": "myshopify.com store"}
    v = fs._accept_opened_post(r, ev, date(2026, 12, 1), None, q, p)
    check("opened post, unverified date + filter -> partial, not qualifying",
          v == "partial" and len(q) == 1 and len(p) == 1
          and fs.DIAG["unverified_date_kept"] == 1 and "_partial_reason" in p[0])
    # opened post, timestamp outside range -> rejected
    r = {"timestamp": NOW_TS - 40 * 86400, "text": "myshopify.com store"}
    v = fs._accept_opened_post(r, ev, date(2026, 12, 1), None, q, p)
    check("opened post, date outside range -> rejected",
          v == "rejected" and len(q) == 1 and len(p) == 1)
    # no date filter: unknown timestamp cannot happen (status no_range), ts wins
    r = {"timestamp": None, "text": "myshopify.com store"}
    v = fs._accept_opened_post(r, ev, None, None, q, p)
    check("no date filter -> no_range counts as verified",
          v == "qualifying" and fs.DIAG["verified_date_matches"] == 1)


# =====================================================================
# 2. End-to-end harness: run the REAL scrape_posts() against a FakePage
# =====================================================================
class _FastSleep:
    async def sleep(self, *a, **k): pass

class FakeLocator:
    @property
    def first(self): return self
    async def count(self): return 0
    async def is_visible(self, timeout=None): return False
    async def click(self, timeout=None): pass

class _Mouse:
    async def wheel(self, *a): pass

class FakePage:
    """Replays scripted search-result DOM. evaluate(CARD_COLLECT_JS) returns
    the next scripted batch; evaluate(..., sid) answers the timestamp-href
    read for that card (None when the card has no [data-utime])."""
    def __init__(self, batches, ts_hrefs=None, body="End of results"):
        self.url = "https://www.facebook.com/search/posts/?q=myshopify.com"
        self._batches = list(batches)
        self._ts_hrefs = ts_hrefs or {}
        self._body = body
    async def goto(self, *a, **k): pass
    async def go_back(self, *a, **k): pass
    async def wait_for_timeout(self, ms): pass
    async def title(self): return "Facebook"
    def locator(self, sel): return FakeLocator()
    @property
    def mouse(self): return _Mouse()
    async def inner_text(self, sel):
        return self._body if sel == "body" else ""
    async def content(self): return "<html><body></body></html>"
    async def eval_on_selector_all(self, sel, js):
        # Faithful browser mimic: count queries return INTS, href queries
        # return lists. (The old fake returned a list for els.length, which
        # made 'if _n > 3' crash with list-vs-int the moment the real
        # scraper compared the count.)
        if "els.length" in js:
            if sel == "[role='main'] [role='article']":
                return 1
            return 5
        if "slice" in js:
            return ["https://www.facebook.com/x/posts/1"] * 5
        return []
    async def evaluate(self, js, arg=None):
        if arg is None:
            return self._batches.pop(0) if self._batches else []
        return self._ts_hrefs.get(arg)   # timestamp-anchor href for card `arg`

class FakeCtx:
    def __init__(self, page): self._page = page
    async def add_init_script(self, s): pass
    async def cookies(self): return [{"name": "c_user", "value": "1"}, {"name": "xs", "value": "2"}]
    async def new_page(self): return self._page

class FakeBrowser:
    def __init__(self, ctx): self._ctx = ctx
    async def new_context(self, **kw): return self._ctx
    async def close(self): pass

class FakeChromium:
    def __init__(self, browser): self._b = browser
    async def launch(self, *a, **k): return self._b

class FakeAsyncPW:
    def __init__(self, browser): self._b = browser
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    @property
    def chromium(self): return FakeChromium(self._b)


def make_card(i, text, post=None, ts=None, ts_href=None, ts_label=None):
    return {"sid": f"s{i}", "identity": f"id{i}", "text": text, "hrefs": [], "pairs": [],
            "post": post, "ts_href": ts_href, "author_name": f"Author {i}",
            "author_url": f"https://www.facebook.com/author{i}", "ts": ts, "ts_label": ts_label}


def run_scrape(tmp, batches, ts_hrefs=None, extract_stub=None):
    """Run the real fs.scrape_posts() against scripted DOM. Returns
    (rc, diag_snapshot, list_of_written_files)."""
    page = FakePage(batches, ts_hrefs)
    ctx = FakeCtx(page)
    orig_pw, orig_state, orig_extract, orig_sleep = \
        fs.async_playwright, fs.STATE_FILE, fs.extract_post, fs.asyncio
    state = Path(tmp) / "fb_state.json"
    state.write_text(json.dumps({"cookies": [{"name": "c_user", "value": "1"},
                                             {"name": "xs", "value": "2"}], "origins": []}))
    fs.async_playwright = lambda: FakeAsyncPW(FakeBrowser(ctx))
    fs.STATE_FILE = state
    if extract_stub:
        fs.extract_post = extract_stub
    fs.asyncio = _FastSleep()
    _fresh_diag()
    try:
        args = types.SimpleNamespace(query="myshopify.com", type="posts", max=2,
                                     inspect_max=10, max_scrolls=5,
                                     posted_since=None, posted_until=None,
                                     active_within=1, out=tmp, headless=True)
        rc = asyncio.run(fs.scrape_posts(args, tmp))
        diag = dict(fs.DIAG)
        files = sorted(Path(tmp).glob("results_*"))
    finally:
        fs.async_playwright = orig_pw
        fs.STATE_FILE = orig_state
        fs.extract_post = orig_extract
        fs.asyncio = orig_sleep
        _fresh_diag()
    return rc, diag, files


# ---------- SCENARIO A: the exact reported bug ----------
def scenario_a(tmp):
    # 14 discovered cards; NONE exposes a post-shaped link; 2 match the keyword
    # on the preview text; NONE has [data-utime] (ts=None) -> the old code
    # kept 2 card records and declared requested_count_reached with 0 opened.
    cards = []
    for i in range(1, 13):
        cards.append(make_card(i, f"totally unrelated post content number {i}"))
    cards.append(make_card(13, "wow check danial.myshopify.com launch today!"))
    cards.append(make_card(14, "myshopify.com stores trending now"))

    async def boom(tab, url):
        raise AssertionError("extract_post must NEVER run in scenario A - no verified permalink exists")
    rc, d, files = run_scrape(tmp, [cards], extract_stub=boom)

    check("A: rc == 0 (feed exhausted is a complete search)", rc == 0, f"rc={rc}")
    check("A: 14 cards discovered", d["result_cards_detected"] == 14, d["result_cards_detected"])
    check("A: 14 unique candidates", d["unique_candidates"] == 14)
    check("A: ZERO candidates opened", d["candidates_inspected"] == 0)
    check("A: ZERO posts fully extracted", d["posts_fully_extracted"] == 0)
    check("A: 12 no-match rejects", d["rejected_no_keyword_match"] == 12, d["rejected_no_keyword_match"])
    check("A: 2 card-only records", d["card_only_records"] == 2)
    check("A: 2 unverified preview matches", d["unverified_keyword_matches"] == 2)
    check("A: 2 unverified dates (active-within 1)", d["unverified_date_kept"] == 2)
    check("A: VERIFIED qualifying == 0", d["qualifying_results"] == 0)
    check("A: partials == 2", d["partial_results"] == 2)
    check("A: verified keyword matches == 0", d["keyword_matches"] == 0)
    check("A: verified date matches == 0", d["verified_date_matches"] == 0)
    check("A: stop reason is feed_exhausted, NOT requested_count_reached",
          d["stop_reason"] == "feed_exhausted", d["stop_reason"])
    check("A: search NOT incomplete (complete source, honest count)",
          d["search_incomplete"] is False and d["search_complete_partial"] is True)

    # ---- inspect the generated reports ----
    jp = next(f for f in files if f.suffix == ".json")
    tp = next(f for f in files if f.suffix == ".txt")
    hp = next(f for f in files if f.suffix == ".html")
    payload = json.loads(jp.read_text(encoding="utf-8"))
    check("A: JSON results list is EMPTY (no manufactured qualifying)",
          payload["results"] == [] and isinstance(payload.get("partials"), list)
          and len(payload["partials"]) == 2)
    reasons = " ".join(p.get("_partial_reason", "") for p in payload["partials"])
    check("A: JSON partials carry the honest reason", "never opened" in reasons)
    txt = tp.read_text(encoding="utf-8")
    check("A: TXT separates UNVERIFIED PARTIALS", "UNVERIFIED PARTIAL RESULTS" in txt
          and "VERIFIED qualifying results: 0" in txt)
    html = hp.read_text(encoding="utf-8")
    check("A: HTML renders partials in a labeled section", 'class="partial"' in html
          and "UNVERIFIED PARTIAL" in html)
    check("A: diagnostics printed into JSON", payload["_diag"]["candidates_inspected"] == 0)
    print(f"      (reports written: {[f.name for f in files]})")


# ---------- SCENARIO B: verified flow still works ----------
def scenario_b(tmp):
    opened_urls = []

    async def fake_extract(tab, url):
        opened_urls.append(url)
        return {"url": url, "type": "post", "post": True, "name": "Some Page",
                "author": "Some Page", "author_url": "https://www.facebook.com/somepage",
                "text": "our new myshopify.com store is now open for everyone",
                "text_truncated": False, "timestamp": NOW_TS,
                "date": datetime.fromtimestamp(NOW_TS, LAGOS).strftime("%Y-%m-%d %H:%M"),
                "date_label": "5 h", "post_permalink": url, "external_links": [],
                "external_links_truncated": False, "warnings": [],
                "see_more": {"found": 0, "clicked": 0, "failed": 0, "expanded": 0,
                             "still_truncated": False},
                "all_hrefs": [], "related_profiles": []}

    # 2 cards whose ONLY post signal is the timestamp anchor href
    # (preview text deliberately lacks the keyword - only the OPENED post matches).
    cards = [
        make_card(1, "preview text without the keyword",
                  ts_href="https://www.facebook.com/somepage/posts/111?__tn__=%2CO%2CP-R",
                  ts=NOW_TS, ts_label="5 h"),
        make_card(2, "another preview without the keyword",
                  ts_href="https://www.facebook.com/otherpage/posts/222",
                  ts=NOW_TS, ts_label="4 h"),
    ]
    rc, d, files = run_scrape(tmp, [cards], extract_stub=fake_extract)

    check("B: both timestamp hrefs opened as posts",
          len(opened_urls) == 2 and any("/posts/111" in u for u in opened_urls), opened_urls)
    check("B: rc == 0, requested_count_reached via VERIFIED posts",
          rc == 0 and d["stop_reason"] == "requested_count_reached", d["stop_reason"])
    check("B: 2 opened / 2 fully extracted", d["candidates_inspected"] == 2
          and d["posts_fully_extracted"] == 2)
    check("B: 2 verified keyword + 2 verified date matches",
          d["keyword_matches"] == 2 and d["verified_date_matches"] == 2)
    check("B: ZERO partials", d["partial_results"] == 0 and d["card_only_records"] == 0)
    check("B: VERIFIED qualifying == 2", d["qualifying_results"] == 2)
    payload = json.loads(next(f for f in files if f.suffix == ".json").read_text(encoding="utf-8"))
    check("B: JSON results == 2, partials empty",
          len(payload["results"]) == 2 and payload["partials"] == [])


# ---------- SCENARIO C: date-unverified opened post is partial, search continues ----------
def scenario_c(tmp):
    calls = []

    async def fake_extract(tab, url):
        calls.append(url)
        ts = NOW_TS if "good" in url else None
        return {"url": url, "type": "post", "post": True, "name": "A", "author": "A",
                "author_url": "https://www.facebook.com/a",
                "text": "myshopify.com store", "text_truncated": False,
                "timestamp": ts,
                "date": datetime.fromtimestamp(ts, LAGOS).strftime("%Y-%m-%d %H:%M") if ts else None,
                "date_label": None, "post_permalink": url, "external_links": [],
                "external_links_truncated": False, "warnings": [],
                "see_more": {"found": 0, "clicked": 0, "failed": 0, "expanded": 0,
                             "still_truncated": False},
                "all_hrefs": [], "related_profiles": []}

    cards = [
        make_card(1, "kw preview", post="https://www.facebook.com/x/posts/unknown-date",
                  ts=None, ts_label="5 h"),
        make_card(2, "kw preview", post="https://www.facebook.com/good/posts/verified-date",
                  ts=NOW_TS, ts_label="2 h"),
    ]
    rc, d, files = run_scrape(tmp, [cards, cards], extract_stub=fake_extract)
    check("C: unverified-date opened post NOT counted, verified one IS",
          d["qualifying_results"] == 1 and d["partial_results"] == 1, (d["qualifying_results"], d["partial_results"]))
    check("C: stop reason NOT requested_count_reached with 1 of 2",
          d["stop_reason"] != "requested_count_reached", d["stop_reason"])
    check("C: search reported complete-but-partial (source ran dry)",
          d["search_complete_partial"] is True, d["stop_reason"])
    payload = json.loads(next(f for f in files if f.suffix == ".json").read_text(encoding="utf-8"))
    check("C: partial carries date-unverified reason",
          "date unverified" in payload["partials"][0].get("_partial_reason", ""))


if __name__ == "__main__":
    _unit_verdicts()
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        scenario_a(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        scenario_b(tmp)
    with tempfile.TemporaryDirectory() as tmp:
        scenario_c(tmp)
    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED: {FAILED}"); sys.exit(1)
    print("ALL REGRESSION TESTS PASSED")
