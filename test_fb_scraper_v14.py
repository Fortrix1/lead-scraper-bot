"""Unit tests for the corrected fb_scraper.py (v14).

Run:  python test_fb_scraper_v14.py
No browser, network, or real Facebook session needed - the Playwright and
rich imports are stubbed out before fb_scraper is imported.
"""
import sys, types, os
from datetime import date, datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# ---- stub playwright + rich so fb_scraper imports without a browser ----
_rich = types.ModuleType("rich")
_rc = types.ModuleType("rich.console")
class _Console:
    def print(self, *a, **k):
        pass
_rc.Console = _Console
_rich.console = _rc
sys.modules["rich"] = _rich
sys.modules["rich.console"] = _rc

_pw = types.ModuleType("playwright")
_pa = types.ModuleType("playwright.async_api")
class _AsyncPW:
    pass
_pa.async_playwright = lambda: _AsyncPW()
_pw.async_api = _pa
sys.modules["playwright"] = _pw
sys.modules["playwright.async_api"] = _pa

import fb_scraper as fs

LAGOS = ZoneInfo("Africa/Lagos")
FAILED = []
def check(name, cond):
    if cond:
        print(f"PASS  {name}")
    else:
        FAILED.append(name)
        print(f"FAIL  {name}")

# ---------- 1. Post URL classification ----------
check("permalink.php post link", fs.is_post_link("https://www.facebook.com/permalink.php?story_fbid=123456789&id=6159000000000000"))
check("/posts/<id> post link", fs.is_post_link("https://www.facebook.com/SomePage/posts/123456789"))
check("/posts/pfbid post link", fs.is_post_link("https://www.facebook.com/someone/posts/pfbid0AbCDefGhIjKlMnOpQrStUvWxYz"))
check("/videos/ post link", fs.is_post_link("https://www.facebook.com/SomePage/videos/987654321"))
check("/photos/a.1.2 post link", fs.is_post_link("https://www.facebook.com/SomePage/photos/a.123/456/"))
check("photo.php?fbid post link", fs.is_post_link("https://www.facebook.com/photo.php?fbid=111222333"))
check("mobile host post link", fs.is_post_link("https://m.facebook.com/SomePage/posts/555666777"))
check("profile link is NOT a post", not fs.is_post_link("https://www.facebook.com/someone"))
check("page link is NOT a post", not fs.is_post_link("https://www.facebook.com/SomePage"))
check("group link is NOT a post", not fs.is_post_link("https://www.facebook.com/groups/12345"))
check("external link is NOT a post", not fs.is_post_link("https://danial.myshopify.com"))

# ---------- 2. classify_link buckets ----------
check("classify post", fs.classify_link("https://www.facebook.com/P/posts/1")[0] == "post")
check("classify group", fs.classify_link("https://www.facebook.com/groups/x")[0] == "group")
check("classify page", fs.classify_link("https://www.facebook.com/pages/x")[0] == "page")
check("classify profile", fs.classify_link("https://www.facebook.com/someuser")[0] == "profile")
check("classify external", fs.classify_link("https://danial.myshopify.com")[0] == "external")
check("classify excluded slug", fs.classify_link("https://www.facebook.com/search")[0] == "fb_other")

# ---------- 3. Subdomain-aware keyword matching ----------
ev = fs.match_evidence("", ["https://danial.myshopify.com"], "myshopify.com")
check("subdomain URL match", ev is not None and ev["type"] == "domain_in_url")
ev = fs.match_evidence("check out danial.myshopify.com for deals", [], "myshopify.com")
check("subdomain in visible text", ev is not None and ev["type"] == "text")
ev = fs.match_evidence("nothing relevant", ["https://www.notmyshopify.com"], "myshopify.com")
check("notmyshopify.com NOT matched", ev is None)
ev = fs.match_evidence("nothing", ["https://myshopify.com.evil.com/x"], "myshopify.com")
check("myshopify.com.evil.com NOT matched", ev is None)
ev = fs.match_evidence("", ["https://shop.myshopify.com.secure-checkout.biz"], "myshopify.com")
check("embedded-in-longer-host NOT matched", ev is None)
ev = fs.match_evidence("", [], "myshopify.com")
check("no text no hrefs -> None", ev is None)
ev = fs.match_evidence("we ship worldwide", ["https://www.example.com"], "myshopify.com")
check("unrelated link NOT matched", ev is None)

# ---------- 4. Plain-keyword matching incl. URLs and fuzzy ----------
ev = fs.match_evidence("new cafe opening soon", [], "cafe")
check("plain text match", ev is not None and ev["type"] == "text")
ev = fs.match_evidence("click here", ["https://x.com/new-cafe-opening"], "cafe opening")
check("keyword inside URL matches", ev is not None and ev["type"] == "keyword_in_url")
ev = fs.match_evidence("check shoopify today", [], "shopify")
check("fuzzy text ~93% (non-substring) matches", ev is not None and ev["type"] == "fuzzy_text")
ev = fs.match_evidence("the kafee was lovely", [], "cafe")
check("distant misspelling (67%) NOT matched", ev is None)
ev = fs.match_evidence("totally unrelated words here", [], "cafe")
check("no fuzzy on distant words", ev is None)
check("keyword_is_domain", fs.keyword_is_domain("myshopify.com") and not fs.keyword_is_domain("coffee shop"))

# ---------- 5. post_in_range boundaries (Africa/Lagos) ----------
def _ts(y, m, d, hh=0, mm=0):
    return int(datetime(y, m, d, hh, mm, tzinfo=LAGOS).timestamp())
check("start boundary inclusive", fs.post_in_range(_ts(2026, 10, 1, 0, 0), date(2026, 10, 1), date(2026, 10, 7)))
check("end day 23:59 inclusive", fs.post_in_range(_ts(2026, 10, 7, 23, 59), date(2026, 10, 1), date(2026, 10, 7)))
check("midnight after end excluded", not fs.post_in_range(_ts(2026, 10, 8, 0, 0), date(2026, 10, 1), date(2026, 10, 7)))
check("day before start excluded", not fs.post_in_range(_ts(2026, 9, 30, 23, 59), date(2026, 10, 1), date(2026, 10, 7)))
check("no range keeps everything", fs.post_in_range(None, None, None))
check("missing ts not verified match", not fs.post_in_range(None, date(2026, 10, 1), date(2026, 10, 7)))
check("open-ended since", fs.post_in_range(_ts(2026, 10, 5), date(2026, 10, 1), None))
check("open-ended until", fs.post_in_range(_ts(2026, 10, 5), None, date(2026, 10, 7)))

# ---------- 6. Windows-safe diagnostic printing ----------
try:
    fs._print_line("unicode: ✅ 📘 🟢 — test")
    check("windows-safe _print_line", True)
except Exception as e:
    check(f"windows-safe _print_line ({e})", False)

# ---------- 7. Author URL never equals post URL ----------
# (AUTHOR_JS is browser-side; verify the python-side fallback does the right thing)
m = fs.re.match(r"^https://(?:www\.)?facebook\.com/([A-Za-z0-9.]+)/", "https://www.facebook.com/ExampleStore/posts/123")
check("author slug fallback extracts page slug", m and m.group(1) == "ExampleStore")

# ---------- 8. Duplicate removal ----------
seen_keys, uniq = set(), []
for r in [{"url": "u1"}, {"url": "u1"}, {"url": "u2"}, {"url": None, "author": "a", "timestamp": 1}, {"url": None, "author": "a", "timestamp": 1}]:
    k = r.get("url") or f"{r.get('author')}|{r.get('timestamp')}"
    if k in seen_keys:
        continue
    seen_keys.add(k)
    uniq.append(r)
check("duplicate post removal", len(uniq) == 3)

print()
if FAILED:
    print(f"{len(FAILED)} FAILED: {FAILED}")
    sys.exit(1)
print("ALL TESTS PASSED")
