#!/usr/bin/env python3
"""fb_scraper_job.py - daemon-side runner for Facebook people/pages/posts searches.

maps_daemon.handle_job() routes {type: "fbscrape", ...} jobs here. We run
fb_scraper.py as a subprocess (it needs the saved fb_state.json login session
and a real browser), then read the newest results_*.json and report the
leads back to Telegram in batches + the JSON file as a document.

v13 changes (matches the rewritten fb_scraper.py):
  * The results JSON is now {"results": [...], "_diag": {...}} - both shapes
    (old plain list, new dict) are accepted.
  * --inspect-max is forwarded from the job payload (default 200) - this is
    the CANDIDATE inspection limit, separate from --max (qualifying results).
  * The diagnostics block (_diag) is summarised in Telegram: how many cards
    were seen, how many candidates inspected, why the search stopped
    (limit reached / Facebook exposed fewer / no keyword match), so a short
    result is never mistaken for a finished search.
  * Post cards show WHY a post matched (match_type + evidence) and the
    author's profile separately from the post permalink.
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
    m.facebook.com/<slug> is what the app expects - it opens the profile
    directly, in the app, on iOS and Android. Desktop browsers simply
    redirect it to www, so nothing breaks on PC."""
    u = str(url or "")
    u = u.replace("https://www.facebook.com", "https://m.facebook.com")
    u = u.replace("https://facebook.com", "https://m.facebook.com")
    return u


def post_card(r, n):
    lines = [f"{n}. 📝 post by {r.get('author') or '(unknown author)'}",
             f"   🔗 {_app_link(r.get('post_permalink') or r.get('url', ''))}"]
    if r.get("author_url") and r.get("author_url") != r.get("url"):
        lines.append(f"   👤 {_app_link(r['author_url'])}")
    if r.get("date"):
        lines.append(f"   🕒 posted: {r['date']}")
    if r.get("match_type"):
        lines.append(f"   🎯 match: {r['match_type']} -> {str(r.get('match_evidence'))[:120]}")
    if r.get("external_links"):
        ext = r["external_links"][:6]
        for l in ext:
            if isinstance(l, dict):
                label = f"{l.get('text')} -> " if l.get("text") else ""
                lines.append(f"   🔗 {label}{l.get('url')}")
            else:
                lines.append(f"   🔗 {l}")
        if len(r["external_links"]) > 6:
            lines.append(f"   ✂️ +{len(r['external_links']) - 6} more links in the JSON")
    if r.get("text"):
        lines.append("   💬 " + str(r["text"])[:1200])
        if len(str(r["text"])) > 1200:
            lines.append(f"   ✂️ preview truncated — full text in the attached JSON")
    if r.get("date_label"):
        lines.append(f"   🕒 facebook label: {r['date_label']}")
    if r.get("error"):
        lines.append(f"   ⚠️ {r['error']}")
    return "\n".join(lines)


def card(r, n):
    if r.get("post"):
        return post_card(r, n)
    lines = [f"{n}. {r.get('name') or '(no name)'}", f"   🔗 {_app_link(r.get('url', ''))}"]
    if r.get("match_type"):
        lines.append(f"   🎯 match: {r['match_type']} -> {str(r.get('match_evidence'))[:120]}")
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


def _diag_summary(diag, kept_count):
    """One honest Telegram line about WHY a search ended the way it did."""
    if not diag:
        return ""
    incomplete = diag.get("search_incomplete")
    reason = diag.get("incomplete_reason", "")
    inspected = diag.get("candidates_inspected", 0)
    cards = diag.get("result_cards_detected", 0)
    limit = diag.get("inspection_limit", 0)
    matched = diag.get("keyword_matches", 0)
    parts = [f"🔎 diagnostics: {cards} cards seen, {inspected} candidates inspected"
             f" (limit {limit}), {matched} keyword matches"]
    if incomplete:
        why = {"inspection_limit_reached":
                   f"inspected the full candidate limit ({limit}) - only {kept_count} qualified",
               "facebook_exposed_limited_candidates":
                   "Facebook stopped exposing more results",
               "facebook_exposed_no_results":
                   "Facebook exposed no result cards for this keyword",
               "no_keyword_match_on_any_card":
                   "the keyword was not found in any result card's text or links"}.get(reason, reason)
        parts.append(f"⚠️ search INCOMPLETE: {why}. Returning the {kept_count} that qualified"
                     + (" - raise the candidate limit to dig deeper." if reason == "inspection_limit_reached" else "."))
    else:
        parts.append(f"✅ search complete - {kept_count} qualifying results.")
    return "\n".join(parts)


def _session_help() -> str:
    return ("On the PC running the daemon, run once:\n"
            "  python fb_scraper.py login\n\n"
            "If the verification / CAPTCHA page won't load in that window, instead:\n"
            "  1. In your NORMAL browser (where you can solve the 2FA/CAPTCHA), "
            "stay logged into facebook.com\n"
            "  2. Export the cookies with the Cookie-Editor extension, save as cookies.json\n"
            "  3. python fb_scraper.py login --cookies cookies.json\n\n"
            "fb_state.json is gitignored - never push it.")


def process_job(data):
    chat_id = str(data.get("chat_id", ""))
    print(f"  [fb] job received, chat_id={chat_id!r}, query={data.get('query')!r}")
    out = BASE_DIR / "fb_results"
    out.mkdir(parents=True, exist_ok=True)

    state_file = BASE_DIR / "fb_state.json"
    if not state_file.exists():
        print("  [fb] no fb_state.json on this machine - cannot run here")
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
        cloud_hint = ("\n\n☁️ This check ran on GitHub's cloud - its IP is a new device to "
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
                "Fix it in your NORMAL browser - where the challenge actually renders:\n"
                "1. Open facebook.com in your everyday browser (same account)\n"
                "2. Complete the verification/2FA there once\n"
                "3. Re-export cookies (Cookie-Editor) and on the daemon PC run:\n"
                "   python fb_scraper.py login --cookies cookies.json\n\n"
                "Your job was NOT run, so nothing was wasted." + cloud_hint)
        elif status == "not_logged_in":
            md.send_telegram(chat_id,
                "⚠️ The saved Facebook session has no active login (the c_user/xs cookies "
                "are missing or expired - probably saved while the verification page was "
                "still spinning). " + where + "\n\n" + _session_help() + "\n\nYour job was NOT run." + cloud_hint)
        elif status == "error":
            md.send_telegram(chat_id,
                "⚠️ The session check could not complete " + where + " - the browser itself "
                "failed to load facebook.com (display/headless/network problem on the daemon "
                "PC), so this is NOT proof the session is dead.\n\n"
                "On the daemon PC run:\n  python fb_scraper.py verify\n\n"
                "to see the exact page. Your job was NOT run." + cloud_hint)
        else:
            md.send_telegram(chat_id,
                "⚠️ Couldn't validate the Facebook session (unexpected error) " + where + ". "
                "On the daemon PC run:\n  python fb_scraper.py login\n\nYour job was NOT run.")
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
           "--inspect-max", str(min(max(int(data.get("inspect_max") or 200), 20), 500)),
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
        f"📘 Facebook search started ({where}): {ftype} \"{data.get('query', '')}\"{ftxt} - "
        "this drives a real browser, reads result-card content (text + real link "
        "destinations), and keeps inspecting candidates until your count is filled. "
        "A few minutes...")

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
        md.send_telegram(chat_id, "⏱️ Facebook job hit its time limit - sending whatever finished.")
    elif proc.returncode not in (0, None, 2):
        # ── A crash (rc 1) is a FAILED job, never "finished". rc 2 means the
        # search was INCOMPLETE - partial results below are kept and labeled. ──
        tail = "\n".join((scraper_out or "").splitlines()[-12:])
        md.send_telegram(chat_id,
            f"❌ Facebook search FAILED — the scraper crashed (exit code "
            f"{proc.returncode}), so the job did NOT complete.\n\n"
            f"Last scraper output:\n{tail[-1400:]}\n\n"
            f"Next steps: run `python fb_scraper.py verify` on the daemon PC to "
            f"see exactly what Facebook served (screenshots/HTML land in "
            f"fb_results/ and fb_debug/).")
        raise RuntimeError(
            f"fb_scraper exited with rc={proc.returncode} - job failed")

    new_files = sorted(set(glob.glob(str(out / "results_*.json"))) - before,
                       key=os.path.getmtime)
    if not new_files:
        md.send_telegram(chat_id,
            "No results were produced - the search likely found 0 candidates "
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
        payload = json.loads(Path(new_files[-1]).read_text(encoding="utf-8"))
    except Exception as e:
        md.send_telegram(chat_id, f"⚠️ Couldn't read the results file: {e}")
        return

    # Accept BOTH shapes: old plain list, new {"results": [...], "_diag": {...}}
    if isinstance(payload, dict):
        kept = payload.get("results") or []
        diag = payload.get("_diag") or {}
    else:
        kept = payload
        diag = {}

    if not kept:
        md.send_telegram(chat_id,
            "0 leads passed your filters. Loosen the country / age / activity filters and try again."
            + ("\n\n" + _diag_summary(diag, 0) if diag else ""))
        return

    print(f"  [fb] {len(kept)} lead(s) kept - sending to {chat_id}")
    incomplete = bool(diag.get("search_incomplete"))
    partial_tag = "⚠️ PARTIAL — " if incomplete else ""
    header = f"📘 {partial_tag}Facebook results — {len(kept)} lead(s) ({ftype})"
    BATCH = 5
    for i in range(0, len(kept), BATCH):
        chunk = kept[i:i + BATCH]
        msg = header + f" — {i + 1}-{i + len(chunk)} of {len(kept)}"
        for j, r in enumerate(chunk, i + 1):
            msg += "\n\n" + card(r, j)
        md.send_telegram(chat_id, msg)
        time.sleep(1)

    # ── honest diagnostics: why the search ended (complete vs limit vs FB) ──
    summary = _diag_summary(diag, len(kept))
    if summary:
        md.send_telegram(chat_id, summary)

    try:
        md.send_telegram_document(chat_id, new_files[-1],
                                  caption=(f"Facebook results — {len(kept)} leads{' (PARTIAL: search incomplete, see diagnostics)' if incomplete else ''} (full JSON incl. diagnostics)"))
    except Exception as e:
        print(f"  FB document send failed: {e}")
