# FIX: scrapes run but results never reach your Telegram (2026-11-29)

## Root cause (proven by your own Actions log)

Your run scraped fine and found the leads:

    🗺️ Best Body Gym
    🗺️ Laguru Fitness Club & Spa
    🗺️ Thara Fitness Studio Abuja
    ...
    telegram to chat 8744044403: FAILED Unauthorized     <-- the kill shot
    job find-1795637923228 finished

`401 Unauthorized` = Telegram rejected the bot token. You moved to a NEW bot,
but the daemon (GitHub Actions AND your local PC) is still sending results with
the OLD bot's token. The scrape works; delivery dies at the last step.

## The fix (5 minutes) — do BOTH places

### 1. GitHub Actions (this fixes /find, /scout, /findco, /fresh)
1. Copy the NEW token from @BotFather (`/mybots` → your new bot → API Token).
2. Repo → **Settings → Secrets and variables → Actions → SCRAPER_BOT_TOKEN → Update**.
3. Commit the new `daemon.yml` from this download (adds a token check that fails
   the run loudly if the secret is ever stale again).

### 2. Your local PC (this fixes /fb Facebook jobs — they only run locally)
FB logins live only on the machine where you ran `python fb_scraper.py login`
(`fb_state.json` is gitignored, so GitHub re-queues FB jobs for your PC).
1. Update `SCRAPER_BOT_TOKEN` in your PC environment (`.env` file, or
   `setx SCRAPER_BOT_TOKEN "NEW_TOKEN"` then open a NEW terminal).
2. Copy the new `maps_daemon.py` over the old one.
3. Restart the daemon: `python maps_daemon.py` (loop mode).

### 3. One-time on the NEW bot
Open the new bot in Telegram and press **/start**. A bot cannot message a
chat that never started it — skipping this gives `403 Forbidden` instead of
`401`, same silent-death symptom.

### 4. Clear the stuck queue marker (only if a job says "already queued")
The bot clears `inflight:` when a job ends, but jobs burned during the
broken-token period may have left yours set. If the bot says you already have
a request running, send it `/cancel` once, then re-run your search.

## What changed in the files

- `maps_daemon.py` — verifies the token with `getMe` at startup and **refuses
  to run** if it's rejected (instead of scraping 20 min and dropping
  everything). Every failed send now prints the exact fix for 401/403/
  chat-not-found instead of a bare "FAILED Unauthorized".
- `daemon.yml` — new "Verify Telegram bot token" step BEFORE the daemon runs:
  a stale secret now fails the workflow with a red X and the exact fix,
  instead of a green checkmark next to an empty chat.

## How to confirm it's fixed

Trigger the workflow manually (Actions → Maps Daemon → Run workflow). You
should see:

    Token OK - bot @YourNewBot (id ...)

then your gyms/leads arriving in the NEW bot's chat.
