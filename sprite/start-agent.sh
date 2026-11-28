#!/usr/bin/env bash
# Start the Claude Code + Telegram channel session in a detached tmux session (idempotent).
# The shim directory comes first on PATH so the Telegram plugin's `bun` can be held back until
# Claude is ready (see shim/bun).
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$HERE/shim:$HOME/.local/bin:$HOME/.bun/bin:/.sprite/languages/bun/bin:$PATH"
tmux has-session -t agent 2>/dev/null && { echo "already running"; exit 0; }
# The agent's home repo (keep in step with common.py).
cd "$HOME/agent-home" || exit 1
tmux new-session -d -s agent "claude --continue --channels plugin:telegram@claude-plugins-official"
echo started
