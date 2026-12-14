# Local Windows setup — lead-scraper-bot

This guide fixes the `UPSTASH_REDIS_REST_URL / UPSTASH_REDIS_REST_TOKEN missing`
error and gets the laptop running all local job types (Facebook, Maps, discovery).

## What was wrong

`maps_daemon.py` read its environment variables **before** any `.env` file was
loaded, and never loaded `.env` at all — so unless the variables were set as
Windows system variables, Python couldn't see them. Starting the script from a
different working directory (e.g. double-clicking a shortcut) made it worse.

## Fix (already applied in the corrected `maps_daemon.py`)

- `python-dotenv` loads `.env` from **the project folder** (the folder that
  contains `maps_daemon.py`), never from the current working directory.
- Real environment variables always win, so GitHub Actions / Vercel are unaffected.
- `python maps_daemon.py --check` validates the whole setup.

## One-time setup

```bat
cd C:\Users\HP\Desktop\lead-scraper-bot

:: 1. Python packages
python -m pip install -r requirements.txt

:: 2. Browser for Playwright
playwright install chromium

:: 3. Environment file
copy .env.example .env
::    -> open .env in Notepad, paste your Upstash REST URL + token and the bot token
```

Get the Redis values from <https://console.upstash.com> → your Redis database →
**REST API** (the two values are literally named `UPSTASH_REDIS_REST_URL` and
`UPSTASH_REDIS_REST_TOKEN`).

## Validate

```bat
python maps_daemon.py --check
```

Expected: `SETUP OK — ready to run.`  Each failing item prints the exact fix.

## Run the worker (loop mode — processes Telegram jobs on this PC)

```bat
start_local.bat
```

or in PowerShell:

```powershell
.\start_local.ps1
```

Either one validates the setup first, then runs the daemon so **Facebook jobs
(`runon=pc`) are picked up from the Redis queue and executed here** while the
window stays open. Press Ctrl+C to stop.

## Facebook session (one-time, on this PC)

```bat
python fb_scraper.py login --cookies cookies.json
```

Export `cookies.json` from your normal browser with the Cookie-Editor extension
while logged into facebook.com (News Feed fully loaded). Verify with:

```bat
python fb_scraper.py verify
```

`fb_state.json` is gitignored — never commit it.

## How local vs cloud jobs are routed (unchanged architecture)

| Job type            | Queue              | Who runs it |
|---------------------|--------------------|-------------|
| Facebook (`runon=pc`)   | `jobs:find:fb` | Only a machine with a live `fb_state.json` (your PC) |
| Facebook (`runon=cloud`)| `jobs:find`    | GitHub Actions, only if `FB_STATE_JSON` + `ALLOW_FB_ON_GITHUB=true` |
| Maps `/find`        | `jobs:find`        | Any daemon (GitHub cron + your PC both drain the same queue) |
| Discovery `/findco` | `jobs:find`       | Any daemon with Google cookies |
| `/fresh` tick       | (no queue)         | Any daemon pass with an empty queue |

PC-only Facebook jobs **cannot** be consumed by GitHub (it checks for
`fb_state.json` before draining `jobs:find:fb`), and cloud jobs never wait on
your laptop — a job re-armed with `resume_after` is skipped until due.

## Deploying to GitHub Actions (unchanged)

Push only `maps_daemon.py`, `fb_scraper.py` and `requirements.txt` — the
workflow already installs from `requirements.txt` (which now includes
`python-dotenv`; harmless in the cloud). Secrets stay in GitHub Secrets.

```bat
git add maps_daemon.py fb_scraper.py requirements.txt
git commit -m "fix local .env loading + accurate FB date handling"
git push
```
