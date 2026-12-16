#!/usr/bin/env bash
# ============================================================
#  Lead Scraper Bot - local worker starter (Linux / WSL / macOS / proot Ubuntu)
#  This is the bash equivalent of start_local.bat - run it inside
#  Ubuntu (proot on Android), WSL, or any normal Linux machine.
#
#  Usage:   bash start_local.sh            -> check setup, then start worker
#           bash start_local.sh --check    -> check setup only
# ============================================================
set -u
cd "$(dirname "$0")" || exit 1

PY=python3
command -v "$PY" >/dev/null 2>&1 || PY=python
if ! command -v "$PY" >/dev/null 2>&1; then
    echo "[ERROR] Python 3 not found. Install it (e.g. apt install python3) and re-run."
    exit 1
fi

# Make sure python-dotenv is available so the .env file loads
if ! "$PY" -c "import dotenv" 2>/dev/null; then
    echo "Installing python-dotenv..."
    "$PY" -m pip install python-dotenv
fi

echo "--- Step 1/2: validating setup ---"
if ! "$PY" maps_daemon.py --check; then
    echo
    echo "[ERROR] Setup is incomplete. Fix the items listed above"
    echo "        (see SETUP_LOCAL.md, or TERMUX_SETUP.md on a phone),"
    echo "        then run this file again."
    exit 1
fi

if [ "${1:-}" = "--check" ]; then
    echo
    echo "Setup check passed. Run without --check to start the worker."
    exit 0
fi

echo
echo "--- Step 2/2: starting local worker (loop mode) ---"
echo "Jobs queued from Telegram while this window is open will run on THIS device."
echo "Press Ctrl+C to stop."
export RUN_MODE=loop
exec "$PY" maps_daemon.py
