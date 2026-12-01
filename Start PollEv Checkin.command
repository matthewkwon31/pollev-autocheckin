#!/bin/zsh
# Double-click in Finder to start the PollEv Check-in web app.
cd "$(dirname "$0")" || exit 1
URL="http://localhost:8765"

if [[ ! -x .venv/bin/python ]]; then
  echo "No .venv found. Set up first:"
  echo "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt && .venv/bin/playwright install chromium"
  read -k1 "?Press any key to close…"; exit 1
fi
source .venv/bin/activate

# Already running? Just open the page.
if curl -fsS "$URL/api/settings" >/dev/null 2>&1; then
  echo "Already running — opening $URL"
  open "$URL"
  exit 0
fi

# Open the browser once the server answers.
( for i in {1..40}; do
    curl -fsS "$URL/api/settings" >/dev/null 2>&1 && { open "$URL"; exit 0; }
    sleep 0.25
  done ) &

echo "Close this window (or press Ctrl+C) to quit the app."
exec python app.py
