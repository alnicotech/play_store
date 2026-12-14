#!/bin/bash
# Ad Library Finder - first run sets everything up, later runs just start it.
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 is not installed. Install it from https://www.python.org/downloads/ and run this again."
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo "First run: setting things up (takes a few minutes, only once)..."
  python3 -m venv .venv || exit 1
fi
source .venv/bin/activate

REQ_SUM="$(cksum requirements.txt | cut -d' ' -f1)"
if [ ! -f ".venv/.installed" ] || [ "$(cat .venv/.installed)" != "$REQ_SUM" ]; then
  pip install --upgrade pip -q
  pip install -r requirements.txt -q || exit 1
  # Backup browser in case Google Chrome is not found
  python -m playwright install chromium || exit 1
  echo "$REQ_SUM" > .venv/.installed
fi

python app.py
