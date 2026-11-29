# FIX DEPLOY — 2026-11-29 (daemon dying with Errno 2)

## What was wrong
GitHub Actions checked out your repo and ran `python3 maps_daemon.py`, but
`maps_daemon.py` was never committed to the repo (it only lived on your PC).
Every run died in ~2 seconds:

    python3: can't open file '.../maps_daemon.py': [Errno 2] No such file or directory

FB session itself is healthy — terminal showed `SESSION OK`.

## What to do (2 minutes)

1. Copy `maps_daemon.py` from this download into your repo folder
   (same folder as `web_discovery.py` / `fb_scraper.py`).

2. Push ONLY that one file:

       cd C:\Users\HP\Desktop\lead-scraper-bot
       git add maps_daemon.py
       git commit -m "add missing maps_daemon.py (fixes Errno 2 daemon crash)"
       git push

3. Watch the next Actions run turn green (Actions tab → run-daemon).

## Notes
- The rebuilt daemon handles: `find` jobs (Google Maps scraping), `discovery`
  jobs (web_discovery), `fbscrape` jobs (fb_scraper_job), and the `/fresh`
  crt.sh tick — and clears each user's `inflight:` lock when a job ends.
- Your FB cookies/session files stay local (gitignored) — don't commit them.
- Optional cleanup (not required for the fix): the repo still contains junk
  committed by accident (`1.11`, `1.40`, `13`, `results/`, and especially
  `api/Urgent Facebook Data File - Kimi.html` + its `_files` folder, ~5MB).
  Remove with `git rm -r --cached` + push when convenient.
