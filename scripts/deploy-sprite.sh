#!/usr/bin/env bash
# Copy sprite/ to ~/agent on the Sprite and install the keepalive hook. Run from anywhere; needs
# the sprite CLI logged in. Restart the wake service afterwards if wake-handler.py changed.
set -euo pipefail
cd "$(dirname "$0")/.."
COPYFILE_DISABLE=1 tar c --no-xattrs --no-mac-metadata -C sprite --exclude __pycache__ --exclude '._*' . | sprite -s my-agent exec -- bash -c \
  'mkdir -p ~/agent ~/.config/agent && rm -f ~/agent/._* && tar x -C ~/agent && chmod +x ~/agent/*.sh ~/agent/*.py ~/agent/shim/bun && python3 ~/agent/install-hooks.py'
echo "deployed to ~/agent on the Sprite"
