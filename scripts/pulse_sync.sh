#!/bin/bash
# Nightly Play Pulse sync. Run by launchd (launchd/com.alnico.adlib-pulse.plist) or by hand.
# Uploads go to the Workers KV namespace play-pulse-meta-ads using this Mac's wrangler login
# (run `npx wrangler login` once). No credentials are stored in this repo or in the plist.
cd "$(dirname "$0")/.." || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PULSE_KV_NAMESPACE_ID="${PULSE_KV_NAMESPACE_ID:-c39bd772ed8c4a56bdbafd521a71414b}"
caffeinate -i -w $$ &

if ! npx --yes wrangler@4 whoami >/dev/null 2>&1; then
  echo "wrangler is not logged in; run: npx wrangler login" >&2
  exit 1
fi

exec nice -n 10 .venv/bin/python pulse_sync.py "$@"
