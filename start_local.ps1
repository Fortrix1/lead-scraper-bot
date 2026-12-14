# ============================================================
#  Lead Scraper Bot — local worker starter (PowerShell)
#  Usage:   .\start_local.ps1           -> check setup, then start worker
#           .\start_local.ps1 -CheckOnly
# ============================================================
param([switch]$CheckOnly)
Set-Location $PSScriptRoot

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] Python not found. Install Python 3.11+ and add it to PATH." -ForegroundColor Red
    exit 1
}

# Make sure python-dotenv is available so .env files load
python -c "import dotenv" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Installing python-dotenv..."
    python -m pip install python-dotenv
}

Write-Host "--- Step 1/2: validating setup ---"
python maps_daemon.py --check
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Setup incomplete. Fix the items above (see SETUP_LOCAL.md), then re-run." -ForegroundColor Red
    exit 1
}

if ($CheckOnly) {
    Write-Host "Setup check passed. Run without -CheckOnly to start the worker." -ForegroundColor Green
    exit 0
}

Write-Host "--- Step 2/2: starting local worker (loop mode) ---"
Write-Host "Jobs queued from Telegram while this window is open will run on this PC. Ctrl+C to stop."
$env:RUN_MODE = "loop"
python maps_daemon.py
