#!/usr/bin/env bash
# Open or close the Sprite's public URL (the Worker needs it public to wake the Sprite).
#   off: token-only. Use this if you get an "unauthorised requests" alert. The waker stops working.
#   on:  public again, so the Cloudflare Worker can wake the Sprite.
set -euo pipefail
case "${1:-}" in
  on)  sprite -s my-agent config update --url-auth public ;;
  off) sprite -s my-agent config update --url-auth sprite ;;
  *)   echo "usage: $0 on|off" >&2; exit 2 ;;
esac
