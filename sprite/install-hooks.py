#!/usr/bin/env python3
"""Add the keepalive hook to the Sprite's user-level Claude Code settings (idempotent).

Keeps every other setting and hook as it is; replaces only entries that run keepalive.py.
"""
import json
import pathlib

SETTINGS = pathlib.Path.home() / ".claude/settings.json"
SCRIPT = pathlib.Path(__file__).resolve().parent / "keepalive.py"
COMMAND = f"python3 {SCRIPT}"
EVENTS = {"PostToolUse": "*", "Stop": None, "UserPromptSubmit": None}

settings = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {}
hooks = settings.setdefault("hooks", {})
for event, matcher in EVENTS.items():
    groups = [g for g in hooks.get(event, [])
              if not any("keepalive.py" in h.get("command", "") for h in g.get("hooks", []))]
    group = {"hooks": [{"type": "command", "command": COMMAND, "timeout": 15}]}
    if matcher:
        group = {"matcher": matcher, **group}
    hooks[event] = groups + [group]

SETTINGS.parent.mkdir(parents=True, exist_ok=True)
SETTINGS.write_text(json.dumps(settings, indent=2) + "\n")
print(f"keepalive hook installed in {SETTINGS}")
