#!/usr/bin/env python3
"""fb_scraper_job.py - daemon-side runner for Facebook people/pages/posts searches.

maps_daemon.handle_job() routes {type: "fbscrape", ...} jobs here. We run
fb_scraper.py as a subprocess (it needs the saved fb_state.json login session
and a real browser), then read the newest results_*.json and report the
leads back to Telegram in batches + the JSON file as a document.

v14 changes (matches the rewritten fb_scraper.py):
  * The results JSON is now {"results": [...], "partials": [...], "_diag": {...}}
    (older shapes: plain list, or dict without "partials" - all accepted).
  * --inspect-max is forwarded from the job payload (default 200) - this is
    the CANDIDATE inspection limit, separate from --max (qualifying results).
  * The diagnostics block (_diag) is summarised in Telegram: how many cards
    were seen, how many candidates were OPENED, how many fully verified
    keyword/date matches qualified, how many unverified card-only partials
    were saved separately, and why the search stopped (limit reached /
    Facebook exposed fewer / no keyword match), so a short result is never
    mistaken for a finished search.
  * Post cards show WHY a post matched (match_type + evidence) and the
    author's profile separately from the post permalink.
  * PARTIALS ARE NEVER SOLD AS RESULTS: unverified card-only records travel
    in their own "partials" list and are delivered under a clearly-labeled
    header - they can never inflate the qualifying count.
"""
import asyncio, glob, html as htmlmod, json, os, queue as _queue, socket, subprocess, sys, threading, time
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


def partial_card(r, n):
    """One unverified card-only partial - always clearly labeled so it can
    never be mistaken for a delivered lead."""
    lines = [f"{n}. ⚠️ UNVERIFIED card preview (not a delivered lead)"]
    if r.get("_partial_reason"):
        lines.append(f"   why: {r['_partial_reason']}")
    if r.get("author"):
        lines.append(f"   👤 {r['author']}")
    if r.get("date"):
        lines.append(f"   🕒 posted: {r['date']}")
    lines.append(f"   🎯 preview match: {r.get('match_type')} -> {str(r.get('match_evidence'))[:120]}")
    if r.get("text"):
        lines.append("   💬 " + str(r["text"])[:600])
        if len(str(r["text"])) > 600:
            lines.append("   ✂️ preview truncated — full card text in the attached JSON")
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


def _diag_summary(diag, kept_count, partial_count=0):
    """One honest Telegram block about WHY a search ended the way it did -
    distinguishing completed / complete-but-partial / incomplete / failed."""
    if not diag:
        return ""
    incomplete = diag.get("search_incomplete")
    partial = diag.get("search_complete_partial")
    reason = diag.get("incomplete_reason", "")
    inspected = diag.get("candidates_inspected", 0)
    cards = diag.get("result_cards_detected", 0)
    limit = diag.get("inspection_limit", 0)
    matched = diag.get("keyword_matches", 0)
    parts = [f"🔎 diagnostics: {cards} cards seen, {inspected} candidates OPENED"
             f" (limit {limit}), {matched} verified keyword matches"]
    if partial_count:
        parts.append(f"🧾 {partial_count} unverified partial result(s) — card previews whose posts "
                     "could not be opened and verified. Saved separately in the JSON; "
                     "NEVER counted toward your requested number.")
    if incomplete:
        why = {"inspection_limit_reached":
                   f"opened the full candidate limit ({limit}) - only {kept_count} verified",
               "facebook_exposed_limited_candidates":
                   "Facebook stopped exposing more results before your count was reached",
               "results_not_loaded":
                   "Facebook never loaded result containers (empty main region)",
               "extraction_no_containers":
                   "anchors existed but no result containers were found",
               "session_rejected":
                   "the saved session was rejected on the search page",
               "no_keyword_match_on_any_card":
                   "the keyword was not found in any result card's text or links",
               "time_budget":
                   "the run hit its safe time limit (FB_SCRAPE_MAX_SECONDS) - raise it for a longer dig",
               "internal_exception":
                   "the scraper hit an internal error mid-run"}.get(reason, reason)
        parts.append(f"⚠️ search INCOMPLETE: {why}. Returning the {kept_count} verified"
                     + (" - raise the candidate limit to dig deeper." if reason == "inspection_limit_reached" else "."))
    elif partial:
        parts.append(f"✅ search COMPLETE (feed exhausted) - Facebook had no more results; "
                     f"{kept_count} verified delivered against your requested count.")
    else:
        parts.append(f"✅ search complete - {kept_count} verified qualifying results.")
    return "\n".join(parts)


def _status_from(diag, kept_count, timed_out=False, crashed_rc=None, no_results_file=False):
    """Single source of truth for job status, shared by the Telegram message
    AND the daemon log line - a failed run can never print 'finished'."""
    if crashed_rc is not None:
        return "failed"
    if timed_out:
        return "timeout_partial" if kept_count else "timeout"
    if no_results_file:
        return "failed"
    if not diag:
        return "completed" if kept_count else "no_results"
    if diag.get("search_incomplete"):
        return "incomplete"
    if diag.get("search_complete_partial"):
        return "complete_partial"
    return "completed" if kept_count else "no_results"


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
    """Returns a status dict: {status, kept, results_file} where status is one of
    completed | complete_partial | incomplete | no_results | timeout_partial |
    timeout | failed. 'kept' counts FULLY VERIFIED results only - unverified
    partials travel separately and are never reported as delivered leads.
    maps_daemon.py prints THIS status next to the job line, so rc=2 / crashed
    jobs are never reported as plain 'finished'."""
    chat_id = str(data.get("chat_id", ""))
    print(f"  [fb] job received, chat_id={chat_id!r}, query={data.get('query')!r}")
    out = BASE_DIR / "fb_results"
    out.mkdir(parents=True, exist_ok=True)

    def _finish(status, kept=0, results_file=None):
        return {"status": status, "kept": kept, "results_file": results_file}

    state_file = BASE_DIR / "fb_state.json"
    if not state_file.exists():
        print("  [fb] no fb_state.json on this machine - cannot run here")
        md.send_telegram(chat_id,
            "⚠️ No Facebook login session on this machine yet.\n\n" + _session_help())
        return _finish("failed")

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
        return _finish("failed")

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
        "this drives a real browser, OPENS each candidate post, and only counts "
        "fully verified results toward your number. Card previews that cannot be "
        "opened are saved separately as unverified partials and never counted. "
        "A few minutes...")

    before = set(glob.glob(str(out / "results_*.json")))
    print(f"  [fb] launching: {' '.join(cmd)}", flush=True)
    proc = subprocess.Popen(cmd, cwd=str(BASE_DIR),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    # STREAM the scraper's output line-by-line while it runs. The old code
    # used proc.communicate(), which buffers EVERYTHING until the process
    # exits - a 10-minute scrape looked completely frozen in the daemon
    # window even though it was working fine. Now every line shows live,
    # and a reader thread + deadline still enforce the 28-minute cap.
    timed_out = False
    lines = []
    q = _queue.Queue()

    def _reader():
        try:
            for line in (proc.stdout or []):
                q.put(line)
        except Exception:
            pass
        q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    deadline = time.time() + 28 * 60
    while True:
        try:
            line = q.get(timeout=5)
        except _queue.Empty:
            if time.time() > deadline:
                timed_out = True
                proc.kill()
                break
            continue
        if line is None:
            break
        if time.time() > deadline:
            timed_out = True
            proc.kill()
            break
        lines.append(line)
        print("  [fb_scraper] " + line.rstrip(), flush=True)
    try:
        proc.wait(timeout=30)
    except Exception:
        proc.kill()
    scraper_out = "".join(lines)
    print(f"  [fb] scraper exited, rc={proc.returncode}, timed_out={timed_out}")
    if timed_out:
        md.send_telegram(chat_id, "⏱️ Facebook job hit its time limit - sending whatever finished.")
    crashed_rc = None
    if proc.returncode not in (0, None) and not (proc.returncode == 2 and not timed_out):
        # rc 1 = crash. rc 2 = INCOMPLETE search (partial results below are
        # kept and labeled) - only when it wasn't a timeout kill.
        crashed_rc = proc.returncode
    if crashed_rc is not None:
        tail = "\n".join((scraper_out or "").splitlines()[-12:])
        md.send_telegram(chat_id,
            f"❌ Facebook search FAILED — the scraper crashed (exit code "
            f"{crashed_rc}), so the job did NOT complete.\n\n"
            f"Last scraper output:\n{tail[-1400:]}\n\n"
            f"Next steps: run `python fb_scraper.py verify` on the daemon PC to "
            f"see exactly what Facebook served (screenshots/HTML land in "
            f"fb_results/ and fb_debug/).")
        return _finish("failed")

    new_files = sorted(set(glob.glob(str(out / "results_*.json"))) - before,
                       key=os.path.getmtime)
    results_file = new_files[-1] if new_files else None
    if not new_files:
        md.send_telegram(chat_id,
            "❌ Facebook search produced no results file - the job did NOT complete. "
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
        return _finish("failed")
    try:
        payload = json.loads(Path(new_files[-1]).read_text(encoding="utf-8"))
    except Exception as e:
        md.send_telegram(chat_id, f"⚠️ Couldn't read the results file: {e}")
        return _finish("failed")

    # Accept ALL historical shapes: old plain list, v14 {"results", "_diag"},
    # v16 {"results", "partials", "_diag"}.
    if isinstance(payload, dict):
        kept = payload.get("results") or []
        partials = payload.get("partials") or []
        diag = payload.get("_diag") or {}
    else:
        kept = payload
        partials = []
        diag = {}

    job_status = _status_from(diag, len(kept), timed_out=timed_out)
    print(f"  [fb] job status: {job_status} ({len(kept)} verified kept,"
          f" {len(partials)} unverified partials)")

    if not kept:
        msg = ("0 fully verified leads passed your filters. Loosen the country / age / "
               "activity filters and try again.")
        if partials:
            msg += (f"\n\n🧾 {len(partials)} unverified partial result(s) (card previews only — "
                    "the posts themselves could not be opened and verified) are saved in the "
                    "attached JSON under \"partials\" and listed below.")
        if diag:
            msg += "\n\n" + _diag_summary(diag, 0, len(partials))
        md.send_telegram(chat_id, msg)
        if partials:
            BATCH = 5
            for i in range(0, len(partials), BATCH):
                chunk = partials[i:i + BATCH]
                pmsg = (f"🧾 UNVERIFIED PARTIALS — {len(partials)} card preview(s), "
                        f"showing {i + 1}-{i + len(chunk)} (never counted as leads)")
                for j, r in enumerate(chunk, i + 1):
                    pmsg += "\n\n" + partial_card(r, j)
                md.send_telegram(chat_id, pmsg)
                time.sleep(1)
        return _finish(job_status)

    print(f"  [fb] {len(kept)} verified lead(s) + {len(partials)} partial(s) - sending to {chat_id}")
    incomplete = bool(diag.get("search_incomplete"))
    partial_complete = bool(diag.get("search_complete_partial")) and not incomplete
    partial_tag = "⚠️ PARTIAL — " if incomplete else \
        ("ℹ️ complete search, fewer matches than requested — " if partial_complete else "")
    header = (f"📘 {partial_tag}Facebook results — {len(kept)} verified lead(s) ({ftype})"
              + (f" + {len(partials)} unverified partial(s) saved separately" if partials else ""))

    # ── CONSOLIDATED OUTPUT: one compact ALL FOUND LINKS index first, then the
    #    full details list - no scrolling back through batches. ──
    index_lines = [f"🔗 ALL FOUND LINKS — {len(kept)} verified post(s), one place, no scrolling back:"]
    for i, r in enumerate(kept, 1):
        link = r.get("post_permalink") or r.get("url") or "(no permalink)"
        author = r.get("author") or ""
        index_lines.append(f"{i}. {link}   {('— ' + author) if author else ''}".rstrip())
    if partials:
        index_lines.append("")
        index_lines.append(f"🧾 unverified partials ({len(partials)} - not leads, see below):")
        for i, r in enumerate(partials, 1):
            link = r.get("post_permalink") or r.get("url") or "(no permalink - card preview only)"
            index_lines.append(f"p{i}. {link}")
    md.send_telegram(chat_id, "\n".join(index_lines))

    BATCH = 5
    for i in range(0, len(kept), BATCH):
        chunk = kept[i:i + BATCH]
        msg = header + f" — {i + 1}-{i + len(chunk)} of {len(kept)}"
        for j, r in enumerate(chunk, i + 1):
            msg += "\n\n" + card(r, j)
        md.send_telegram(chat_id, msg)
        time.sleep(1)

    # ── unverified partials: clearly labeled, never mixed with leads ──
    if partials:
        for i in range(0, len(partials), BATCH):
            chunk = partials[i:i + BATCH]
            pmsg = (f"🧾 UNVERIFIED PARTIAL RESULTS — card previews only, NOT counted "
                    f"toward your requested number — {i + 1}-{i + len(chunk)} of {len(partials)}")
            for j, r in enumerate(chunk, i + 1):
                pmsg += "\n\n" + partial_card(r, j)
            md.send_telegram(chat_id, pmsg)
            time.sleep(1)

    # ── honest diagnostics: why the search ended (complete vs limit vs FB) ──
    summary = _diag_summary(diag, len(kept), len(partials))
    if summary:
        md.send_telegram(chat_id, summary)

    # ── deliver the complete reports: JSON (data) + TXT (readable) + HTML (clickable) ──
    stem = str(Path(new_files[-1]).with_suffix(""))
    for path, cap in ((new_files[-1], f"Facebook results — {len(kept)} verified leads"
                       + (f" + {len(partials)} unverified partials" if partials else "")
                       + (" (PARTIAL: search incomplete, see diagnostics)" if incomplete else "")
                       + " — full JSON incl. diagnostics"),
                      (stem + ".txt", "Full TXT report — complete text of every verified post + labeled partials"),
                      (stem + ".html", "Full HTML report — open in a browser, every link clickable")):
        if os.path.exists(path):
            try:
                md.send_telegram_document(chat_id, path, caption=cap)
            except Exception as e:
                print(f"  FB document send failed ({os.path.basename(path)}): {e}")
    return _finish(job_status, kept=len(kept), results_file=new_files[-1])
