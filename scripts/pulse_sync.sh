#!/bin/bash
# Nightly Play Pulse sync. Run by launchd (launchd/com.alnico.adlib-pulse.plist) or by hand.
# R2 credentials come from the macOS Keychain, never from files:
#   security add-generic-password -s adlib-pulse-r2 -a endpoint          -w '<https://<account>.r2.cloudflarestorage.com>'
#   security add-generic-password -s adlib-pulse-r2 -a access_key_id     -w '<key id>'
#   security add-generic-password -s adlib-pulse-r2 -a secret_access_key -w '<secret>'
cd "$(dirname "$0")/.." || exit 1
caffeinate -i -w $$ &

kc() { security find-generic-password -s adlib-pulse-r2 -a "$1" -w 2>/dev/null; }
R2_ENDPOINT="$(kc endpoint)"
AWS_ACCESS_KEY_ID="$(kc access_key_id)"
AWS_SECRET_ACCESS_KEY="$(kc secret_access_key)"
if [ -z "$R2_ENDPOINT" ] || [ -z "$AWS_ACCESS_KEY_ID" ] || [ -z "$AWS_SECRET_ACCESS_KEY" ]; then
  echo "R2 credentials missing from the Keychain (service adlib-pulse-r2); see the top of this script." >&2
  exit 1
fi
export R2_ENDPOINT AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

exec nice -n 10 .venv/bin/python pulse_sync.py "$@"
