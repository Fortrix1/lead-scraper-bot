# Running the bot on your PHONE with Termux (Android)

This guide replaces `start_local.bat` (Windows-only) so the worker — and
therefore your Facebook scans — can run on the phone that's with you 24/7.

> **Why the extra Ubuntu container?** Playwright's bundled browser driver is
> built for normal Linux (glibc). Android/Termux uses a different C library,
> so the driver simply won't start in plain Termux. Inside
> `proot-distro ubuntu` everything is normal Linux, and Playwright +
> Chromium work exactly like on a PC. Your project folder lives in Termux home
> and is visible inside Ubuntu at the **same path**, so `.env`,
> `fb_state.json` and all scripts are shared.

---

## 1. Install Termux (5 min)

Install **Termux from F-Droid** (the Play Store build is outdated):

1. Install F-Droid from <https://f-droid.org>
2. In F-Droid, search **Termux** and install it
3. Open Termux and run:

```bash
pkg update && pkg upgrade -y
pkg install -y proot-distro termux-api
```

## 2. Put the project on your phone

Easiest: copy the whole `lead-scraper-bot` folder to
`Internal storage > Download`, then:

```bash
termux-setup-storage        # grant storage permission when asked
cp -r /sdcard/Download/lead-scraper-bot ~/lead-scraper-bot
cd ~/lead-scraper-bot
```

(Or `git clone` your repo instead.)

## 3. Configure the environment

```bash
cp .env.example .env
nano .env                   # fill in UPSTASH_REDIS_REST_URL,
                            # UPSTASH_REDIS_REST_TOKEN, SCRAPER_BOT_TOKEN
```

Get the Redis values from <https://console.upstash.com> → your database →
**REST API** (both are literally named `UPSTASH_REDIS_REST_URL` /
`UPSTASH_REDIS_REST_TOKEN`).

## 4. One-time Facebook login (do this ONCE, anywhere)

`fb_scraper.py login` opens a visible Chrome window — that can't work in a
headless phone container, so create the session on a **PC** (any PC, once):

```bat
:: on the PC
cd lead-scraper-bot
python fb_scraper.py login
:: Chrome opens -> log in -> solve any CAPTCHA -> ENTER at the News Feed
```

Then copy the resulting `fb_state.json` to the phone:

```bash
# on the PC: copy fb_state.json into Internal storage > Download
# on the phone, in Termux:
cp /sdcard/Download/fb_state.json ~/lead-scraper-bot/fb_state.json
```

> Phone-only alternative: Kiwi Browser (Android) supports Chrome extensions —
> install **Cookie-Editor**, export your `facebook.com` cookies while logged
> in, save as `cookies.json` in Download, then run
> `python fb_scraper.py login --cookies /sdcard/Download/cookies.json`
> inside the Ubuntu container (see §6 for entering it). If Facebook shows a
> checkpoint, complete it in your normal Facebook app first, then re-export.

## 5. One-command setup + run

```bash
cd ~/lead-scraper-bot
bash start_termux.sh
```

The first run installs Ubuntu + all dependencies (a few minutes, one-time).
After the setup check passes it starts the worker in loop mode. **Leave the
Termux session open** — Facebook jobs (`runon=pc`, the bot default) are now
executed by your phone within ~2 minutes of queueing.

Restart later: just run `bash start_termux.sh` again (setup is skipped).

## 6. Manual / debugging route (inside the Ubuntu container)

```bash
proot-distro login ubuntu
cd /data/data/com.termux/files/home/lead-scraper-bot   # same path as in Termux
python3 maps_daemon.py --check                       # validate setup
python3 fb_scraper.py verify                         # check the FB session
RUN_MODE=loop python3 maps_daemon.py                 # run the worker
```

## 7. Keep the phone awake so jobs never wait

- In Termux, before starting: `termux-wake-lock` (start_termux.sh does this)
- Android settings → Apps → Termux → Battery → **Unrestricted**
- Optional autostart after reboot: install **Termux:Boot** (F-Droid) and put
  `bash ~/lead-scraper-bot/start_termux.sh` into
  `~/.termux/boot/start-bot.sh`

## 8. How jobs route with a phone worker (unchanged logic)

| Where you tap /fb | What happens |
|---|---|
| Phone daemon running + `fb_state.json` present | The phone runs the scan itself, results to Telegram |
| Phone offline, no PC daemon | Job waits in the PC-only queue; the moment your phone comes online it runs. You'll get **one** "queued for your PC/phone" notice (once per hour at most), not a flood |
| GitHub Actions | Never touches FB jobs without `ALLOW_FB_ON_GITHUB=true` — it just moves them to the phone queue |

## 9. Troubleshooting

| Symptom | Fix |
|---|---|
| "queued for your PC/phone" repeats | Fixed in this build (`maps_daemon.py`): once per hour max, stored in Redis. Also send `/cancel` to the bot once to clear stale jobs from before the fix |
| `verify` says checkpoint/not logged in | Open facebook.com in your normal browser/app, complete the verification, re-export cookies/`fb_state.json`, copy to the phone |
| Chromium crashes inside Ubuntu | `proot-distro login ubuntu` then `apt-get update && apt-get upgrade -y` and `python3 -m playwright install --with-deps chromium` |
| "No module named ..." | Inside Ubuntu: `pip3 install -r requirements.txt` |
| `redis unreachable` in --check | `.env` values wrong or missing — copy them exactly from the Upstash console |
