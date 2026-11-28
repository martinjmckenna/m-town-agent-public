#!/usr/bin/env bash
# Run Obsidian Headless Sync on the vault in a detached tmux session called `vault` (idempotent).
# The session syncs once (edits made while the Sprite slept), touches ~/.agent/vault-pulled so
# wake.py knows, then syncs continuously. If `ob` exits (network drop, a bad wake), the loop
# restarts it after 10 s. While the Sprite sleeps it is frozen or killed like everything else;
# wake.py calls this on every wake.
VAULT="$HOME/agent-home/vault"
STATE="$HOME/.agent"
LOG="$STATE/vault-sync.log"
MARK="$STATE/vault-pulled"
mkdir -p "$STATE"
not_set_up() { echo "vault sync not set up: $1"; touch "$MARK"; exit 0; }  # nothing to wait for
OB="$(PATH="$HOME/.local/bin:$PATH" command -v ob)" || not_set_up "ob not installed"
[ -d "$VAULT" ] || not_set_up "$VAULT missing"
tmux has-session -t vault 2>/dev/null && { echo "vault sync already running"; exit 0; }
rm -f "$MARK"
tmux new-session -d -s vault "
  stamp() { echo \"\$(date -u '+%F %T') \$*\" >>'$LOG'; }
  stamp 'ob sync (first)'; '$OB' sync --path '$VAULT' >>'$LOG' 2>&1; stamp \"first sync exit \$?\"
  touch '$MARK'
  while true; do
    stamp 'ob sync --continuous'; '$OB' sync --continuous --path '$VAULT' >>'$LOG' 2>&1
    stamp \"continuous sync exit \$?, restarting in 10 s\"; sleep 10
  done"
echo "vault sync started"
