#!/usr/bin/env bash
# Replace the wake secret on the Sprite and in the Cloudflare Worker. The new value is generated
# here and only travels through pipes, never through arguments or output.
# Between the two updates the Worker's calls are refused (403) for a few seconds; that is harmless.
set -euo pipefail
cd "$(dirname "$0")/.."
NEW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s' "$NEW" | sprite -s my-agent exec -- bash -c \
  'umask 077; mkdir -p ~/.config/agent && cat > ~/.config/agent/wake-secret'
sprite -s my-agent exec -- sprite-env services restart wake >/dev/null
printf '%s' "$NEW" | (cd worker && npx wrangler secret put WAKE_SECRET >/dev/null)
echo "wake secret rotated on the Sprite and in the Worker"
