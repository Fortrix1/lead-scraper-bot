#!/usr/bin/env python3
"""fb_scraper_job.py - daemon-side runner for Facebook people/pages searches.

maps_daemon.handle_job() routes {type: "fbscrape", ...} jobs here. We run
fb_scraper.py as a subprocess (it needs the saved fb_state.json login session
and a real browser), then read the newest results_*.json and report the
leads back to Telegram in batches + the JSON file as a document.

FIX: the session is now VALIDATED BEFORE the search runs (fb_scraper.
verify_session_report) instead of discovering a broken/mid-verification
session after 25 minutes of nothing. If the session is missing, expired, or
Facebook is showing a checkpoint/2FA wall on it, the user gets an exact
Telegram message telling them what to do — no more silent empty runs.
"""
import asyncio, glob, html as htmlmod, json, os, socket, subprocess, sys, time
from urllib.parse import quote_plus
from pathlib import Path

import maps_daemon as md
import fb_scraper

BASE_DIR = Path(__file__).resolve().parent


def _app_link(url):
    """facebook.com profile URLs make the Facebook APP open a blank white
    page on phones (the app mishandles www.facebook.com/<slug> web links).
    m.facebook.com/<slug> is what the app expects — it opens the profile
    directly, in the app, on iOS and Android. Desktop browsers simply
    redirect it to www, so nothing breaks on PC."""
    u = str(url or "")
    u = u.replace("https://www.facebook.com", "https://m.facebook.com")
    u = u.replace("https://facebook.com", "https://m.facebook.com")
    return u


def post_card(r, n):
    lines = [f"{n}. 📝 post by {r.get('author') or '(unknown author)'}",
             f"   🔗 {_app_link(r.get('url', ''))}"]
    if r.get("author_url"):
        lines.append(f"   👤 {_app_link(r['author_url'])}")
    if r.get("date"):
        lines.append(f"   🕒 posted: {r['date']}")
    if r.get("text"):
        lines.append("   💬 " + str(r["text"])[:220])
    if r.get("error"):
        lines.append(f"   ⚠️ {r['error']}")
    return "\n".join(lines)


def card(r, n):
    if r.get("post"):
        return post_card(r, n)
    lines = [f"{n}. {r.get('name') or '(no name)'}", f"   🔗 {_app_link(r.get('url', ''))}"]
    if r.get("location"):
        lines.append(f"   📍 {r['location']}")
    ago = r.get("last_post_days_ago")
    if ago is not None:
        tag = "🟢 active" if ago <= 7 else ("🟡" if ago <= 30 else "🟠")
        lines.append(f"   🕒 last post: {r.get('last_post_date', '')} ({ago:.0f}d ago) {tag}")
    else:
        lines.append("   🕒 activity: unknown (no dated posts visible)")
    if r.get("inferred_age_years") is not None:
        lines.append(f"   🎂 ~{r['inferred_age_years']}y old")
    if r.get("website"):
        lines.append(f"   🌐 {r['website']}")
    if r.get("email"):
        lines.append(f"   📧 {r['email']}")
    if r.get("phone"):
        lines.append(f"   📱 {r['phone']}")
    if r.get("error"):
        lines.append(f"   ⚠️ {r['error']}")
    return "\n".join(lines)

def _esc(s):
    return htmlmod.escape(str(s if s is not None else ""))


def write_fb_reports(kept, out_dir, query_label, filters_txt):
    """Neat TXT + browser HTML for a finished Facebook job.

    The HTML opens in any browser and every detail is a live link: the
    profile name opens Facebook, 📍 searches the location on Google Maps,
    🌐 opens their website, 📧 writes an email, 📱 starts a call.
    """
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = Path(out_dir)
    txt_path = base / f"fb_report_{stamp}.txt"
    html_path = base / f"fb_report_{stamp}.html"
    when = time.strftime("%Y-%m-%d %H:%M")
    title = f"Facebook results — {query_label}"

    # ── neat TXT ──
    lines = [f"📘 {title}{filters_txt}", f"Generated: {when}",
             f"{len(kept)} lead(s)", ""]
    bar = "─" * 46
    for n, r in enumerate(kept, 1):
        lines.append(bar)
        if r.get("post"):
            lines.append(f"{n}. 📝 post by {r.get('author') or '(unknown author)'}")
            lines.append(f"   🔗 {_app_link(r.get('url', ''))}")
            if r.get("author_url"):
                lines.append(f"   👤 {_app_link(r['author_url'])}")
            if r.get("date"):
                lines.append(f"   🕒 posted: {r['date']}")
            if r.get("text"):
                lines.append("   💬 " + str(r["text"])[:220])
            if r.get("error"):
                lines.append(f"   ⚠️ {r['error']}")
            continue
        lines.append(f"{n}. {r.get('name') or '(no name)'}")
        lines.append(f"   🔗 {_app_link(r.get('url', ''))}")
        if r.get("location"):
            lines.append(f"   📍 {r['location']}")
        ago = r.get("last_post_days_ago")
        if ago is not None:
            tag = "🟢 active" if ago <= 7 else ("🟡" if ago <= 30 else "🟠")
            lines.append(f"   🕒 last post: {r.get('last_post_date', '')} ({ago:.0f}d ago) {tag}")
        else:
            lines.append("   🕒 activity: unknown (no dated posts visible)")
        if r.get("inferred_age_years") is not None:
            lines.append(f"   🎂 ~{r['inferred_age_years']}y old")
        if r.get("website"):
            lines.append(f"   🌐 {r['website']}")
        if r.get("email"):
            lines.append(f"   📧 {r['email']}")
        if r.get("phone"):
            lines.append(f"   📱 {r['phone']}")
        if r.get("error"):
            lines.append(f"   ⚠️ {r['error']}")
    lines.append(bar)
    txt_path.write_text("\n".join(lines), encoding="utf-8")

    # ── browser HTML ──
    cards = []
    for n, r in enumerate(kept, 1):
        if r.get("post"):
            _pname = _esc(r.get("author") or "(post)")
            _purl = str(r.get("url") or "")
            _prows = []
            if _purl:
                _prows.append('<a class="row" href="' + _esc(_app_link(_purl)) + '" target="_blank" rel="noopener">'
                              '<span class="ico">📝</span><span>Open post</span>'
                              '<span class="go">open ↗</span></a>')
            if r.get("author_url"):
                _prows.append('<a class="row" href="' + _esc(_app_link(r["author_url"])) + '" target="_blank" rel="noopener">'
                              '<span class="ico">👤</span><span>' + _pname + '</span>'
                              '<span class="go">profile ↗</span></a>')
            if r.get("date"):
                _prows.append('<div class="row"><span class="ico">🕒</span><span>posted: '
                              + _esc(str(r["date"])) + '</span></div>')
            if r.get("text"):
                _prows.append('<div class="row"><span class="ico">💬</span><span>'
                              + _esc(str(r["text"])[:220]) + '</span></div>')
            _phead = ('<a href="' + _esc(_app_link(_purl)) + '" target="_blank" rel="noopener">' + _pname + '</a>') if _purl else _pname
            cards.append('<article class="card"><div class="top"><span class="num">#'
                         + str(n) + '</span><h2>📝 ' + _phead + '</h2></div>'
                         '<div class="rows">' + "".join(_prows) + '</div></article>')
            continue
        name = _esc(r.get("name") or "(no name)")
        url = str(r.get("url") or "")
        rows = []
        app_url = _app_link(url)
        if app_url:
            rows.append('<a class="row" href="' + _esc(app_url) + '" target="_blank" rel="noopener">'
                        '<span class="ico">📘</span><span>Facebook profile</span>'
                        '<span class="go">open ↗</span></a>')
        if r.get("location"):
            loc = str(r["location"])
            gm = ("https://www.google.com/maps/search/?api=1&query=" +
                  quote_plus(loc))
            rows.append('<a class="row" href="' + _esc(gm) + '" target="_blank" rel="noopener">'
                        '<span class="ico">📍</span><span>' + _esc(loc) + '</span>'
                        '<span class="go">map ↗</span></a>')
        ago = r.get("last_post_days_ago")
        if ago is not None:
            tag = "🟢 active" if ago <= 7 else ("🟡" if ago <= 30 else "🟠")
            rows.append('<div class="row"><span class="ico">🕒</span><span>last post: '
                        + _esc(str(r.get("last_post_date") or "")) + ' ('
                        + f"{ago:.0f}" + 'd ago) ' + tag + '</span></div>')
        else:
            rows.append('<div class="row"><span class="ico">🕒</span>'
                        '<span>activity unknown (no dated posts visible)</span></div>')
        if r.get("inferred_age_years") is not None:
            rows.append('<div class="row"><span class="ico">🎂</span><span>~'
                        + str(r["inferred_age_years"]) + 'y old</span></div>')
        if r.get("website"):
            w = str(r["website"])
            host = w.split("//")[-1].split("/")[0]
            rows.append('<a class="row" href="' + _esc(w) + '" target="_blank" rel="noopener">'
                        '<span class="ico">🌐</span><span>' + _esc(host) + '</span>'
                        '<span class="go">open ↗</span></a>')
        if r.get("email"):
            e = str(r["email"])
            rows.append('<a class="row" href="mailto:' + _esc(e) + '">'
                        '<span class="ico">📧</span><span>' + _esc(e) + '</span>'
                        '<span class="go">write ↗</span></a>')
        if r.get("phone"):
            tel = "".join(ch for ch in str(r["phone"]) if ch.isdigit() or ch == "+")
            rows.append('<a class="row" href="tel:' + _esc(tel) + '">'
                        '<span class="ico">📱</span><span>' + _esc(str(r["phone"])) + '</span>'
                        '<span class="go">call ↗</span></a>')
        head_link = ('<a href="' + _esc(_app_link(url)) + '" target="_blank" rel="noopener">' + name + '</a>') if url else name
        cards.append('<article class="card"><div class="top"><span class="num">#'
                     + str(n) + '</span><h2>' + head_link + '</h2></div>'
                     '<div class="rows">' + "".join(rows) + '</div></article>')

    head = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>' + _esc(title) + '</title>'
        '<style>'
        ':root{--bg:#0b1220;--card:#111c33;--line:#1f2c4d;--txt:#e6edf7;--mut:#8ea0bf;--acc:#38bdf8}'
        '*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);'
        'font:15px/1.5 -apple-system,"Segoe UI",Roboto,Arial,sans-serif;padding:28px 14px 60px}'
        'a{color:var(--acc);text-decoration:none}'
        'header{max-width:820px;margin:0 auto 18px}'
        'h1{font-size:22px;margin:0 0 6px}.meta{color:var(--mut);font-size:13px}'
        'main{max-width:820px;margin:0 auto;display:grid;gap:14px}'
        '.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px}'
        '.top{display:flex;align-items:center;gap:10px}'
        '.num{color:var(--mut);font-size:13px;min-width:30px}'
        'h2{font-size:17px;margin:0;flex:1}'
        '.rows{margin-top:10px;display:grid;gap:6px}'
        '.row{display:flex;align-items:center;gap:10px;background:#0b1428;border:1px solid var(--line);'
        'border-radius:10px;padding:10px 12px;color:var(--txt)}'
        'a.row:hover{border-color:var(--acc)}'
        '.ico{width:22px;text-align:center}'
        '.go{margin-left:auto;color:var(--mut);font-size:12px;white-space:nowrap}'
        'footer{max-width:820px;margin:26px auto 0;color:var(--mut);font-size:12px;text-align:center}'
        '</style></head><body>'
    )
    body = (
        '<header><h1>📘 ' + _esc(title) + '</h1>'
        '<div class="meta">Generated ' + when + ' · ' + str(len(kept)) + ' lead(s)</div></header>'
        '<main>' + "".join(cards) + '</main>'
        '<footer>Tap any row to open it — profile, map, website, email or call. Profile links use m.facebook.com so they open straight into the Facebook app on your phone.</footer>'
        '</body></html>'
    )
    html_path.write_text(head + body, encoding="utf-8")
    return str(txt_path), str(html_path)



def _session_help() -> str:
    return ("On the PC running the daemon, run once:\n"
            "  python fb_scraper.py login\n\n"
            "If the verification / CAPTCHA page won't load in that window, instead:\n"
            "  1. In your NORMAL browser (where you can solve the 2FA/CAPTCHA), "
            "stay logged into facebook.com\n"
            "  2. Export the cookies with the Cookie-Editor extension, save as cookies.json\n"
            "  3. python fb_scraper.py login --cookies cookies.json\n\n"
            "fb_state.json is gitignored — never push it.")


def process_job(data):
    chat_id = str(data.get("chat_id", ""))
    print(f"  [fb] job received, chat_id={chat_id!r}, query={data.get('query')!r}")
    out = BASE_DIR / "fb_results"
    out.mkdir(parents=True, exist_ok=True)

    state_file = BASE_DIR / "fb_state.json"
    if not state_file.exists():
        print("  [fb] no fb_state.json on this machine — cannot run here")
        md.send_telegram(chat_id,
            "⚠️ No Facebook login session on this machine yet.\n\n" + _session_help())
        return

    # ── Validate the session BEFORE driving a real search ──
    try:
        status = asyncio.run(fb_scraper.verify_session_report())
    except Exception as e:
        status = "unknown"
        print(f"  [fb] session pre-check failed to run: {e}")
    print(f"  [fb] session pre-check: {status}")

    if status != "ok":
        on_github = os.environ.get("GITHUB_ACTIONS") == "true"
        host = socket.gethostname()
        where = f"(checked on: {'GitHub cloud' if on_github else host})"
        cloud_hint = ("\n\n☁️ This check ran on GitHub's cloud — its IP is a new device to "
                      "Facebook and sessions often get killed there. Most reliable: switch the "
                      "bot's FB menu to 🖥 My PC mode; or re-export fresh cookies on your PC "
                      "(`python fb_scraper.py login --cookies cookies.json`), re-run "
                      "`python fb_scraper.py verify`, and update the FB_STATE_JSON secret.") \
                     if on_github else ""
        if status == "checkpoint":
            md.send_telegram(chat_id,
                "🚧 Facebook is showing a verification / 2FA / CAPTCHA wall on the saved "
                "session " + where + " (this is the spinning Meta-logo page that never loads in an "
                "automated browser).\n\n"
                "Fix it in your NORMAL browser — where the challenge actually renders:\n"
                "1. Open facebook.com in your everyday browser (same account)\n"
                "2. Complete the verification/2FA there once\n"
                "3. Re-export cookies (Cookie-Editor) and on the daemon PC run:\n"
                "   python fb_scraper.py login --cookies cookies.json\n\n"
                "Your job was NOT run, so nothing was wasted." + cloud_hint)
        elif status == "not_logged_in":
            md.send_telegram(chat_id,
                "⚠️ The saved Facebook session has no active login (the c_user/xs cookies "
                "are missing or expired — probably saved while the verification page was "
                "still spinning). " + where + "\n\n" + _session_help() + "\n\nYour job was NOT run." + cloud_hint)
        elif status == "error":
            md.send_telegram(chat_id,
                "⚠️ The session check could not complete " + where + " — the browser itself "
                "failed to load facebook.com (display/headless/network problem on the daemon "
                "PC), so this is NOT proof the session is dead.\n\n"
                "On the daemon PC run:\n  python fb_scraper.py verify\n\n"
                "to see the exact page. Your job was NOT run." + cloud_hint)
        else:
            md.send_telegram(chat_id,
                "⚠️ Couldn't validate the Facebook session (unexpected error) " + where + ". "
                "On the daemon PC run:\n  python fb_scraper.py login\n\nYour job was NOT run.")
        # Attach whatever the checker captured so "doesn't work" becomes
        # "here is the exact page Facebook served".
        dbg = BASE_DIR / "fb_debug"
        for name, cap in (("verify.png", "Screenshot of what Facebook served"),
                          ("verify.txt", "Session check report")):
            p = dbg / name
            if p.exists():
                try:
                    md.send_telegram_document(chat_id, str(p), caption=cap)
                except Exception as e:
                    print(f"  [fb] debug send failed ({name}): {e}")
        return

    _ft = str(data.get("ftype") or "pages")
    ftype = _ft if _ft in ("people", "pages", "posts") else "pages"
    cmd = [sys.executable, str(BASE_DIR / "fb_scraper.py"), "scrape",
           "--query", str(data.get("query", "")),
           "--type", ftype,
           "--max", str(min(max(int(data.get("max") or 20), 1), 40)),
           "--max-scrolls", "25",
           "--out", str(out)]
    if data.get("country"):
        cmd += ["--country", str(data["country"])]
    if data.get("min_age_years"):
        cmd += ["--min-age-years", str(int(data["min_age_years"]))]
    if data.get("active_within"):
        cmd += ["--active-within", str(int(data["active_within"]))]
    if data.get("active_from"):
        cmd += ["--posted-since", str(data["active_from"])]
    if data.get("active_until"):
        cmd += ["--posted-until", str(data["active_until"])]

    filters = []
    if data.get("country"):     filters.append(f"country {data['country']}")
    if data.get("min_age_years"): filters.append(f"age ≥{data['min_age_years']}y")
    if data.get("active_within"): filters.append(f"posted ≤{data['active_within']}d ago")
    if data.get("active_from"):   filters.append(f"posted since {data['active_from']}")
    if data.get("active_until"):  filters.append(f"posted until {data['active_until']}")
    ftxt = f" [{', '.join(filters)}]" if filters else ""

    on_github = os.environ.get("GITHUB_ACTIONS") == "true"
    where = ("☁️ GitHub cloud" if on_github else f"🖥 this PC ({socket.gethostname()})")
    md.send_telegram(chat_id,
        f"📘 Facebook search started ({where}): {ftype} \"{data.get('query', '')}\"{ftxt} — "
        "this drives a real browser and visits each profile live. A few minutes...")

    before = set(glob.glob(str(out / "results_*.json")))
    print(f"  [fb] launching: {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, cwd=str(BASE_DIR),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    timed_out = False
    try:
        scraper_out, _ = proc.communicate(timeout=28 * 60)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        scraper_out, _ = proc.communicate()
    for line in (scraper_out or "").splitlines():
        print("  [fb_scraper] " + line)
    print(f"  [fb] scraper exited, rc={proc.returncode}, timed_out={timed_out}")
    if timed_out:
        md.send_telegram(chat_id, "⏱️ Facebook job hit its time limit — sending whatever finished.")

    new_files = sorted(set(glob.glob(str(out / "results_*.json"))) - before,
                       key=os.path.getmtime)
    if not new_files:
        md.send_telegram(chat_id,
            "No results were produced — the search likely found 0 links "
            "(or the session was rejected mid-run). "
            "I'm sending you the screenshot the browser saw, plus the raw page, "
            "so you can see exactly what Facebook served. "
            "If it shows a login/verification page, re-run: python fb_scraper.py login")
        shot = out / "debug_search.png"
        page = out / "debug_search.html"
        if shot.exists():
            md.send_telegram_document(chat_id, str(shot),
                                      caption="What Facebook served the scraper (screenshot)")
        if page.exists():
            md.send_telegram_document(chat_id, str(page),
                                      caption="Raw HTML of what Facebook served")
        return
    try:
        kept = json.loads(Path(new_files[-1]).read_text(encoding="utf-8"))
    except Exception as e:
        md.send_telegram(chat_id, f"⚠️ Couldn't read the results file: {e}")
        return

    if not kept:
        md.send_telegram(chat_id,
            "0 leads passed your filters. Loosen the country / age / activity filters and try again.")
        return

    print(f"  [fb] {len(kept)} lead(s) kept — sending to {chat_id}")
    header = f"📘 Facebook results — {len(kept)} lead(s) ({ftype})"
    BATCH = 5
    for i in range(0, len(kept), BATCH):
        chunk = kept[i:i + BATCH]
        msg = header + f" — {i + 1}-{i + len(chunk)} of {len(kept)}"
        for j, r in enumerate(chunk, i + 1):
            msg += "\n\n" + card(r, j)
        md.send_telegram(chat_id, msg)
        time.sleep(1)
    try:
        md.send_telegram_document(chat_id, new_files[-1],
                                  caption=f"Facebook results — {len(kept)} leads (full JSON)")
    except Exception as e:
        print(f"  FB document send failed: {e}")

    # ── neat TXT + browser HTML (clickable phone / email / website / map) ──
    try:
        txt_path, html_path = write_fb_reports(
            kept, out, f'{ftype} "{data.get("query", "")}"', ftxt)
        md.send_telegram_document(chat_id, txt_path,
                                  caption=f"📄 TXT report — {len(kept)} leads, ready to copy")
        md.send_telegram_document(chat_id, html_path,
                                  caption="🌐 HTML report — open in your browser; tap any "
                                          "phone, email or link to go straight there")
    except Exception as e:
        print(f"  FB report files failed: {e}")