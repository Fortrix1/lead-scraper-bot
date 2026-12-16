#!/usr/bin/env bash
# ============================================================
#  Lead Scraper Bot - Termux (Android phone) one-command setup + worker
#
#  Playwright's browser driver cannot run in plain Termux (Android's libc
#  is different), so this script runs the worker inside an Ubuntu container
#  via proot-distro. Everything - project files, .env, fb_state.json - lives
#  in your Termux home folder, which the container sees at the SAME path.
#
#  Run from the Termux shell:   bash start_termux.sh
#  (First run takes a few minutes: it installs Ubuntu + deps + Chromium.)
# ============================================================
set -eu
cd "$(dirname "$0")" || exit 1
PROJECT_DIR="$(pwd)"

echo "==> Checking proot-distro..."
pkg install -y proot-distro

if ! proot-distro login ubuntu -- true 2>/dev/null; then
    echo "==> Installing Ubuntu container (one-time)..."
    proot-distro install ubuntu
fi

echo "==> Installing Python deps + Chromium inside Ubuntu (one-time)..."
proot-distro login ubuntu -- bash -lc "
set -e
apt-get update
apt-get install -y python3 python3-pip
cd '$PROJECT_DIR'
pip3 install -r requirements.txt --break-system-packages 2>/dev/null \
    || pip3 install -r requirements.txt
python3 -m playwright install --with-deps chromium
"

echo
echo "==> Validating setup inside Ubuntu..."
if ! proot-distro login ubuntu -- bash -lc "cd '$PROJECT_DIR' && python3 maps_daemon.py --check"; then
    echo "[ERROR] Setup incomplete - fix the items above, then re-run this script."
    exit 1
fi

echo
echo "==> Starting the worker (keep this Termux session open)..."
echo "    Facebook jobs with runon=pc now run on THIS PHONE, as long as"
echo "    fb_state.json sits in this folder. Ctrl+C to stop."
termux-wake-lock 2>/dev/null || true          # keep CPU awake while running
trap 'termux-wake-unlock 2>/dev/null || true' EXIT
proot-distro login ubuntu -- bash -lc "cd '$PROJECT_DIR' && RUN_MODE=loop python3 maps_daemon.py"
