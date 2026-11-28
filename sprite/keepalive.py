#!/usr/bin/env python3
"""Claude Code hook: keep the Sprite awake while the agent is busy or has just replied.

Installed (by install-hooks.py) on PostToolUse, Stop and UserPromptSubmit. Each call extends
the Tasks API hold to KEEPALIVE_MINUTES from now, charged to the daily budget. When nothing
happens for that long the hold lapses and the Sprite sleeps. Must never block or fail Claude.
"""
import sys

KEEPALIVE_MINUTES = 10
MIN_EXTENSION_S = 60  # skip the API call if the hold would grow by less than this

try:
    sys.stdin.read()  # hook payload; not needed
    from common import hold, log
    if not hold(KEEPALIVE_MINUTES, min_extension_s=MIN_EXTENSION_S):
        log("keepalive: daily budget used; not extending the hold")
except Exception:
    pass
sys.exit(0)
