"""Fixture tests for the rewritten fb_scraper.py posts pipeline (v16).

Run:  python test_fb_posts_fixtures.py
No browser, network or real Facebook session needed.
"""
import json, os, sys, tempfile, types
from datetime import date, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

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

FAILED = []
def check(name, cond, extra=""):
    if cond: print(f"PASS  {name}")
    else:
        FAILED.append(name); print(f"FAIL  {name} {extra}")

LAGOS = ZoneInfo("Africa/Lagos")
ts = int(datetime(2026, 12, 13, 10, 30, tzinfo=LAGOS).timestamp())

SAMPLE = [
    {"url": "https://www.facebook.com/SomePage/posts/123456789",
     "type": "post", "post": True, "name": "Some Page",
     "author": "Some Page", "author_url": "https://www.facebook.com/SomePage",
     "text": "Check out our new store at danial.myshopify.com - big launch today! " * 40,
     "text_truncated": False, "timestamp": ts, "date": "2026-12-13 10:30",
     "date_label": "December 13, 2026 at 10:30 AM",
     "post_permalink": "https://www.facebook.com/SomePage/posts/123456789",
     "external_links": [{"url": "https://danial.myshopify.com", "text": "visit our shop"}],
     "external_links_truncated": False, "warnings": [],
     "see_more": {"found": 1, "clicked": 1, "failed": 0, "expanded": 1, "still_truncated": False},
     "match_type": "domain_in_url", "match_evidence": "https://danial.myshopify.com",
     "date_filter_status": "within_range", "all_hrefs": [], "related_profiles": []},
    {"url": None, "type": "post", "post": True, "name": "Jane Doe",
     "author": "Jane Doe", "author_url": "https://www.facebook.com/jane.doe",
     "text": "myshopify.com stores are trending", "text_truncated": False,
     "timestamp": None, "date": None, "date_label": None, "post_permalink": None,
     "external_links": [], "external_links_truncated": False,
     "warnings": ["no post permalink on the card - card-level data only, not opened"],
     "see_more": {"found": 0, "clicked": 0, "failed": 0, "expanded": 0, "still_truncated": False},
     "match_type": "text", "match_evidence": "myshopify.com",
     "date_filter_status": "unknown_date_kept", "all_hrefs": [], "related_profiles": [],
     "card_only": True},
]

PARTIAL = dict(SAMPLE[1])
PARTIAL["_partial_reason"] = ("no post permalink exposed and no verified post-specific "
                                "control could open it - card-level preview only, post never opened")

DIAG_COMPLETE = {"keyword": "myshopify.com", "search_incomplete": False,
                 "search_complete_partial": False, "candidates_inspected": 12,
                 "inspection_limit": 200, "result_cards_detected": 14,
                 "unique_candidates": 14}

with tempfile.TemporaryDirectory() as tmp:
    jp, tp, hp = fs.write_post_reports(SAMPLE, [PARTIAL], DIAG_COMPLETE, tmp, "20261214_test")
    data = json.loads(Path(jp).read_text(encoding="utf-8"))
    check("JSON roundtrip keeps verified + partials separate",
          len(data["results"]) == 2 and len(data["partials"]) == 1)
    check("JSON keeps FULL text (no 2000-char preview)", len(data["results"][0]["text"]) > 2000)
    check("JSON keeps author separate from permalink",
          data["results"][0]["author_url"] != data["results"][0]["post_permalink"])
    check("JSON keeps warnings", len(data["results"][1]["warnings"]) == 1)
    check("JSON partials carry the honest reason",
          "never opened" in data["partials"][0]["_partial_reason"])
    txt = Path(tp).read_text(encoding="utf-8")
    check("TXT contains both permalinks + card-only marker",
          "posts/123456789" in txt and "card-level data only" in txt)
    check("TXT full text present", "big launch today" in txt)
    check("TXT contains match reason", "domain_in_url" in txt)
    check("TXT separates UNVERIFIED PARTIALS", "UNVERIFIED PARTIAL RESULTS" in txt
          and "PARTIAL 1 (UNVERIFIED" in txt)
    check("TXT reports discovered/opened counters",
          "candidates discovered: 14" in txt and "candidates opened: 12" in txt)
    html = Path(hp).read_text(encoding="utf-8")
    check("HTML has clickable permalink", 'href="https://www.facebook.com/SomePage/posts/123456789"' in html)
    check("HTML has clickable external link", 'href="https://danial.myshopify.com"' in html)
    check("HTML separates posts", html.count("<article") == 3)  # 2 verified + 1 partial
    check("HTML renders partials labeled", 'class="partial"' in html and "UNVERIFIED PARTIAL" in html)
    # Incomplete status wording
    d2 = dict(DIAG_COMPLETE); d2.update(search_incomplete=True, incomplete_reason="inspection_limit_reached")
    _, tp2, _ = fs.write_post_reports(SAMPLE[:1], [], d2, tmp, "20261214_test2")
    check("TXT marks INCOMPLETE status", "INCOMPLETE - inspection_limit_reached" in Path(tp2).read_text(encoding="utf-8"))
    # Complete-partial wording
    d3 = dict(DIAG_COMPLETE); d3.update(search_complete_partial=True)
    _, tp3, _ = fs.write_post_reports(SAMPLE[:1], [], d3, tmp, "20261214_test3")
    check("TXT marks complete-but-partial", "complete (feed exhausted" in Path(tp3).read_text(encoding="utf-8"))

# --- _card_record: partial-only, never carries a fabricated permalink ---
ev = {"type": "text", "evidence": "myshopify.com"}
card = {"identity": "x|y|z", "post": None, "text": "hello myshopify.com world",
        "hrefs": [], "pairs": [], "ts": ts, "ts_label": "1d",
        "author_url": "https://www.facebook.com/jane", "author_name": "Jane",
        "sid": "s1"}
rec = fs._card_record(card, ev)
check("card record keeps text", "myshopify.com" in rec["text"])
check("card record permalink is None (never fabricated)", rec["post_permalink"] is None)
check("card record carries warning", any("not opened" in w for w in rec["warnings"]))
check("card record keeps author", rec["author"] == "Jane")
check("card record converts ts to date", rec["date"] == "2026-12-13 10:30")

# --- timestamp-permalink helpers never invent links ---
class _TSPage:
    def __init__(self, href): self._href = href; self.url = "https://www.facebook.com/search/posts/?q=x"
    async def evaluate(self, js, arg=None): return self._href

async def _ts_tests():
    # post-shaped relative timestamp href is absolutized + verified
    u = await fs._timestamp_permalink(_TSPage("/story.php?story_fbid=123&id=456"), "s1")
    check("timestamp href story.php resolved", u == "https://www.facebook.com/story.php?story_fbid=123&id=456", u)
    # non-post href (profile) is rejected
    u = await fs._timestamp_permalink(_TSPage("/someprofile"), "s1")
    check("non-post timestamp href rejected", u is None)
    # external href is rejected
    u = await fs._timestamp_permalink(_TSPage("https://danial.myshopify.com"), "s1")
    check("external timestamp href rejected", u is None)
asyncio_run = __import__("asyncio").run
asyncio_run(_ts_tests())

# --- _date_filter_status ---
check("no_range", fs._date_filter_status(ts, None, None) == "no_range")
check("within_range", fs._date_filter_status(ts, date(2026,12,1), date(2026,12,14)) == "within_range")
check("outside_range", fs._date_filter_status(ts, date(2026,1,1), date(2026,2,1)) == "outside_range")
check("unknown_date_kept", fs._date_filter_status(None, date(2026,12,1), None) == "unknown_date_kept")

# --- END_OF_RESULTS_PAT ---
check("detects 'End of results'", bool(fs.END_OF_RESULTS_PAT.search("...End of results")))
check("detects 'No more results'", bool(fs.END_OF_RESULTS_PAT.search("No more results for myshopify.com")))
check("ignores normal post text", not fs.END_OF_RESULTS_PAT.search("great results with my new store"))

# --- is_post_link still guards card-level identity ---
check("is_post_link guards", fs.is_post_link("https://www.facebook.com/x/posts/1")
      and not fs.is_post_link("https://www.facebook.com/x"))
check("story.php guarded by facebook host", fs.is_post_link("https://www.facebook.com/story.php?story_fbid=1&id=2")
      and not fs.is_post_link("https://notfb.com/story.php?story_fbid=1&id=2"))

print()
if FAILED:
    print(f"{len(FAILED)} FAILED: {FAILED}"); sys.exit(1)
print("ALL FIXTURE TESTS PASSED")
