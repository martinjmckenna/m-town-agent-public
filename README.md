# m-town-agent

**A family assistant that lives in your pocket, sleeps when you do, and costs nothing while it naps.**

m-town-agent is an always-on personal agent: [Claude Code](https://code.claude.com) running on a
[Fly.io Sprite](https://docs.fly.io/sprites/index.md), reached over Telegram from a phone. You text
it like a person ("what's the weather this weekend?", "how long to the airport by train on
Friday?", "remind me at 8 to add bananas to the grocery order") and it gets on with the errand.

## What it does

- **Runs errands:** reminders, calendar checks, email triage, weather, directions and travel times,
  place search (with photos sent back to the chat), and web research.
- **Keeps the notes:** it reads and edits an Obsidian vault that sits on the Sprite and is synced by
  [Obsidian Headless Sync](https://obsidian.md/help/sync/headless), so its edits show up in
  Obsidian on the phone within seconds, laptop or no laptop.
- **Listens:** voice notes are transcribed with Gemini and acted on; the reply is the result, not
  the transcript.
- **Does the heavy lifting elsewhere:** research and big data pulls go to sub-agents, so the one
  long-running Telegram conversation stays small.
- **Remembers to do things later:** scheduled jobs ("every Sunday evening, check...") live in a
  `schedule.yaml` it edits and pushes itself, and they fire even while the Sprite is asleep.

## Why a Sprite, and why sleeping matters

A personal agent spends almost all of its life waiting. On a Sprite, waiting is free: the machine
goes idle about 30 s after the last activity and stops billing. The trick is waking it up again at
the right moment, and not losing anything in between:

- Telegram holds unread messages for 24 h, so a message sent to a sleeping agent just waits.
- A **Cloudflare Worker** cron runs every minute. It *peeks* at Telegram's `getUpdates` without
  acknowledging anything, and reads `schedule.yaml` from GitHub. Something waiting or due? It POSTs
  `/wake` to the Sprite with a secret.
- On the Sprite, `wake-handler.py` takes a Tasks API hold before it even answers, and `wake.py`
  resumes `claude --continue` in tmux. Keepalive hooks push the hold out while Claude works, so it
  falls asleep about 10 min after the last thing it did.
- A **daily budget** (480 awake minutes by default) caps the bill if something ever loops.

## Engineering we're proud of

- **The lost-first-message fix.** On a cold start the Telegram plugin used to poll, and so
  acknowledge, the waiting message before Claude Code was ready for it: the very message that woke
  the agent vanished, every time. A tiny `bun` shim on the PATH now holds the plugin behind a
  *gate* until Claude is ready, while Telegram keeps the message safe. (Details under "Cold wake"
  below.)
- **Schedules that outlive sleep.** Timed jobs are plain YAML in git. The Worker, not the Sprite,
  watches the clock, so "remind me Thursday at 6" works even if nothing has run for days.
- **No secrets in the agent.** Google Places, Weather and Routes, Gemini, Kagi and GitHub are all
  reached through **Sprites gateway connectors**, which add the credentials on the way out. No API
  key lives on the Sprite, so none can leak into a transcript or a reply.
- **Dead sockets, fixed.** A frozen Sprite never hears that Telegram dropped its long poll, so
  `wake.py` tightens the kernel's TCP timeouts and the plugin reconnects in about a minute rather
  than fifteen.

## At a glance

```
 phone ⇄ Telegram ◀─peek every minute── Cloudflare Worker ──reads── schedule.yaml (GitHub)
                                               │
                                               │ POST /wake + secret
                                               ▼
                        Sprite: wake-handler.py → wake.py → Claude Code (tmux)
                                                              │
                                ┌─────────────────────────────┼──────────────────────┐
                                ▼                             ▼                      ▼
                     Sprites gateway connectors      Obsidian vault ⇄ phone     replies on Telegram
                (Places, Weather, Routes, Gemini,     (Headless Sync)
                        Kagi, GitHub)
```

## About this copy

This is a public copy of a private, personal repo, with its history dropped and personal details
(names, Sprite and Worker URLs, ids, private repos) replaced by placeholders such as `my-agent`,
`agent-home` and `YOUR-SPRITE-URL`. The home repo it refers to (`~/agent-home`: the agent's
CLAUDE.md, skills and `schedule.yaml`) is private and not included; the voice-note and sub-agent
habits above live there.

## Status

Deployed and in daily use. The Sprite-side pieces and the Cloudflare Worker are live, and both wake
paths have worked end to end, with nothing run by hand:


- **Warm** (Sprite asleep, session frozen): a Telegram message woke it through the Worker and was
  answered (2026-11-23). Re-tested with the TCP timeouts and plugin gate in place (2026-11-24, frozen
  for about 100 s): the plugin fetched the message about 3 s after the wake and Claude replied.
- **Cold** (no processes left): the Worker's cron woke the Sprite and `wake.py` restarted Claude with
  `--continue`. Since the plugin gate (below) the plugin delivers the first message itself, about 6 s
  after the wake (2026-11-24, one run). Before the gate it was lost every time (three of three) and
  `wake.py` had to paste it in, about 35 s after the wake. Add up to 60 s for the next cron tick.

## How it fits together (in detail)

```
you ──Telegram──▶ Telegram servers (hold unread messages for up to 24h)
                        ▲
                        │ peek (getUpdates, acknowledges nothing)
              Cloudflare Worker (cron, every minute)
                        │ pending message from the allowed user? POST /wake + secret
                        │ schedule entry due? POST /wake + secret + {"task", "prompt"}
                        ▼
              Sprite URL ──▶ wake-handler.py ──▶ wake.py
                                                   │ 1. hold the Sprite awake (Tasks API, 10 min)
                                                   │ cold start only:
                                                   │ 2. close the plugin gate, copy pending messages
                                                   │ 3. start tmux: claude --continue --channels telegram
                                                   │ 4. when Claude is ready, open the gate: the plugin
                                                   │    starts polling and delivers what Telegram queued
                                                   │    (not ready in 150 s? save the screen, restart
                                                   │    Claude if it died, wait 240 s more; still not:
                                                   │    tell the owner, tasks stay queued)
                                                   │ 5. safety net: paste in anything still missing
                                                   │ 6. paste in any queued scheduled task (warm or cold)
                                                   ▼
                              Claude Code + Telegram channel plugin ──▶ replies on Telegram
                                        │ hooks (tool use, reply, prompt)
                                        ▼
                              keepalive.py: extend the hold to 10 min from now
```

The agent is one long-running Claude Code session with the Telegram
[channel](https://code.claude.com/docs/en/channels.md) plugin (`telegram@claude-plugins-official`).
Messages arrive in that session; Claude answers through the plugin's `reply` tool. Sub-agents, skills,
`/loop` and scheduled prompts all work inside it.

**Vault** (live since 2026-11-24): the session runs in `~/agent-home`, a clone of a slim, private
"home" repo whose CLAUDE.md imports the vault's own and overrides it for the Sprite. The Obsidian
vault sits inside it at `~/agent-home/vault`, kept in sync by
[Obsidian Headless Sync](https://obsidian.md/help/sync/headless) instead of git, so the agent's edits reach Obsidian on the phone without the laptop running.
`start-vault-sync.sh` runs it in a tmux session called `vault`: one `ob sync` (edits made while the
Sprite slept), then `ob sync --continuous`, restarted if it exits. On a cold start `wake.py` starts it
alongside Claude and waits for the first sync (up to about 20 s after closing the plugin gate) before
it lets the plugin deliver messages. On a warm wake it restarts the session only if it is gone.
Setup steps are in the home repo's README. Skills come from the Claude account, not the vault.

## Why this exists: what we learned about Sprites + Channels

- A Sprite goes idle ~30 s after the last activity. Open **outbound** connections (the plugin's
  Telegram long poll) do not keep it awake, and processes are frozen (warm) or killed (cold).
- Telegram keeps unread messages server-side for 24 h while nobody is polling, so a message sent while
  the Sprite sleeps is not lost, as long as something wakes the Sprite.
- **Warm wake**: processes survive, the plugin resumes polling and delivers the queued message.
  But while the Sprite is frozen, Telegram drops the plugin's idle connection and the frozen kernel
  never learns of it. After the wake the plugin's next poll sits on that dead connection until Linux
  gives up: about 15 min by default (measured: no delivery for 4+ min with a socket stuck
  retransmitting). `wake.py` therefore sets `tcp_retries2=6`, `tcp_keepalive_intvl=10` and
  `tcp_keepalive_probes=3` on every wake (via passwordless `sudo sysctl`), so a dead connection is
  dropped within about a minute and the plugin's own retry reconnects. These apply to the whole
  Sprite; `ss -K` (killing just that socket) is not supported by the Sprite's kernel.
- An inbound request wakes the Sprite only briefly, so the wake handler takes the Tasks API hold
  **before** it answers, not in `wake.py` afterwards.
- **Cold wake** (all processes gone): the plugin polls and acknowledges queued messages before Claude
  Code is ready to receive channel events, so the **first message was silently dropped** (reproduced on
  every cold start we tried before the fix: three of three). Telegram acknowledges a message once a
  later poll moves past it, and a message that arrives while Claude is starting is lost the same way.
  The fix is a **plugin gate**: Claude Code starts the plugin as `bun run ... start`, so a `bun` shim
  (`sprite/shim/bun`) first on the PATH inside the agent's tmux session waits while
  `~/.agent/plugin-gate` exists. `wake.py` closes the gate, starts Claude, waits until it is ready (plus
  3 s), then opens the gate; Telegram holds every message in the meantime. The shim never waits more
  than 25 s after the gate was made (Claude gives up on an MCP server that does not answer in about
  30 s), so a crashed `wake.py` cannot wedge the plugin. As a safety net `wake.py` still copies the
  queue before and after startup and re-injects anything missing from Claude's transcript.
- The Sprites API `status` field was unreliable (reported `cold` while the session was active), so the
  waker does not use it. A Telegram `409 Conflict` on peek means a poller is active, i.e. awake.

## Layout

| Path | What |
|---|---|
| `sprite/start-agent.sh` | Idempotent: starts the detached tmux session running Claude with the Telegram channel (`--continue`), with `shim/` first on the PATH. |
| `sprite/start-vault-sync.sh` | Idempotent: starts Obsidian Headless Sync on the vault in the `vault` tmux session (first sync, then continuous; log in `~/.agent/vault-sync.log`). Does nothing if `ob` or the vault is missing. |
| `sprite/shim/bun` | PATH shim that holds the Telegram plugin back while the plugin gate exists (see "Cold wake" above). |
| `sprite/common.py` | Shared helpers: logging (`~/.agent/wake.log`, rotated at 1 MB; `wake.py` errors in `~/.agent/wake-stderr.log`), the daily budget, the Tasks API hold, the plugin gate, the unauthorised-request counter, TCP timeouts, Telegram, and the scheduled-task queue (`~/.agent/tasks/`: validation, spool, expiry). |
| `sprite/wake.py` | Holds the Sprite awake for 10 min (within a daily budget), starts the session if it is gone (behind the plugin gate), recovers dropped messages, then pastes in any queued scheduled task. Only accepts messages from IDs in the plugin's `access.json` allowlist. |
| `sprite/wake-handler.py` | HTTP service on port 8080 (the Sprite's public URL). When `X-Wake-Secret` matches, reads an optional `{"task", "prompt"}` body (400 if malformed, 413 over 4 KB), takes the hold, queues the task, starts `wake.py` and answers 202; answers 429 with `resume_at` when the budget is used up. Counts requests that fail the secret check and alerts on Telegram past a threshold. |
| `sprite/keepalive.py` | Claude Code hook (PostToolUse, Stop, UserPromptSubmit): extends the hold to 10 min from now, so the Sprite stays up while Claude works and sleeps ~10 min after the last activity. |
| `sprite/install-hooks.py` | Adds the keepalive hook to `~/.claude/settings.json` on the Sprite (idempotent). |
| `worker/` | Cloudflare Worker, cron `* * * * *`, no public routes. Peeks at Telegram and calls the wake URL; reads `schedule.yaml` from GitHub and fires due scheduled wakes; on 429 it pauses itself in KV until the budget resets. Tests: `npm test`; type-check: `npm run typecheck`. |
| `worker/src/schedule.ts` | Parses `schedule.yaml` (daily, weekly and one-off entries, Europe/Dublin time) and works out what is due now. |
| `sprite/schedule.py` | The agent's editor for `schedule.yaml` in the home repo: `add`, `list`, `remove`, `prune`, `check`. Validates, commits and pushes. |
| `scripts/deploy-sprite.sh` | Copies `sprite/` to `~/agent` on the Sprite and installs the hook. Restart the `wake` service afterwards if `wake-handler.py` changed. |
| `scripts/wake-url.sh` | `on` / `off`: make the Sprite URL public (the Worker needs it) or token-only (the kill switch). |
| `scripts/rotate-wake-secret.sh` | Replaces the wake secret on the Sprite and in the Worker; the value only travels through pipes. |
| `tests/` | Unit tests for the budget, delivery check, plugin gate shim, abuse counter, vault sync script (the tmux test is skipped without tmux), the scheduled-task payload, queue and injection (including the real handler on a local port), and `schedule.py` against a local git remote: `uvx --with pyyaml --with tzdata pytest tests` (the `schedule.py` tests are skipped without PyYAML). |

## Scheduled wakes

The Worker can also wake the Sprite at set times, so the session does a job while nobody is
talking to it ("Thursday 18:00 remind me to water the plants", a daily heartbeat).
The agent schedules these itself when the owner asks on Telegram, and the owner can read them on
GitHub.

**The schedule** is `schedule.yaml` in the home repo, soonest first, times in Europe/Dublin:

```yaml
- name: water-plants
  at: "2026-11-26 18:00"          # one-off; or  daily: "08:30"  or  weekly: "mon,thu 18:00"
  prompt: Remind the owner to water the plants.
```

There are three kinds: one-off (`at`), daily and weekly. A **series** ("every morning for the next
three days") is several one-offs named `NAME-1`, `NAME-2`, …, made by one `add` with `--at`
given once per time. Each run leaves the file once it has fired, and `remove NAME` cancels the
rest. The Worker sees only ordinary one-offs.

**The agent edits it with `sprite/schedule.py`** (`~/agent/schedule.py add|list|remove`), as the
`schedule-task` skill in the home repo (`.claude/skills/schedule-task/SKILL.md`) tells it to.
The script validates the entry, writes the file (soonest first), commits only `schedule.yaml` and
pushes it with the repo's existing deploy key, so no new credential is needed on the Sprite. It
refuses to rewrite a file that has errors in it, and it pulls before every change, so an edit
the owner makes on GitHub isn't lost. It's a uv script (PyYAML and tzdata come from its inline
metadata; the Sprite has no PyYAML). Both sides read every YAML value as a plain string, so an
unquoted `18:00` is never the number 1080.

How a wake runs:

1. Every minute the Worker fetches `schedule.yaml` through the GitHub contents API with
   `GITHUB_TOKEN` (fine-grained, read-only Contents on the home repo). If GitHub can't be reached or
   the file is missing, that minute has no schedule. Bad entries are logged and skipped, and the
   rest still run.
2. It works out which entries fell due in the last 30 minutes (Europe/Dublin wall-clock time; the
   30 minutes of grace cover a missed tick, a GitHub outage or a Sprite that answered 5xx). It skips
   any whose occurrence is already in KV (`fired:<name>` = that occurrence's local
   `YYYY-MM-DDTHH:MM`).
3. For each one it POSTs `{"task": "<name>", "prompt": "<text>"}` to the wake URL with the usual
   `X-Wake-Secret`. Any answer other than 5xx marks the occurrence as fired (so a 403 or 400 doesn't
   wake the Sprite every minute). A 429 also pauses the Worker as before. A wake for a task also
   picks up any pending Telegram message, so the Worker skips its peek that minute.
4. `wake-handler.py` reads and validates the body only after the secret check: a task name of
   1 to 64 of `A-Z a-z 0-9 _ . -`, and a prompt of up to 2,000 characters with control characters
   removed, at most 4 KB in all. If the budget allows, it takes the hold, writes the task to
   `~/.agent/tasks/` and starts `wake.py`. If the budget is used up, it answers 429 and the task is
   dropped (logged).
5. `wake.py` pastes each queued task into the Claude session once the session is up, warm or cold
   (on a cold start, after the plugin gate opens and missed messages are recovered):
   `[Scheduled task water-plants at 18:00, not a message from the owner] <prompt>`, plus a line
   giving the `chat_id` to reply to. It logs whether the prompt reached the transcript. If another
   `wake.py` is running, a run with a queued task waits for it (up to 4 min) instead of quitting.
   A task that sits in the queue for more than 2 h is dropped, not run late.
6. **Pruning:** `wake.py` then runs `schedule.py prune --fired <names>`. That removes the one-off
   entries that just ran, plus any one-off more than 30 minutes past (missed), then commits and
   pushes. Daily and weekly entries stay until removed. A failed prune is only logged: KV already
   stops the slot firing twice, and the next prune catches it.
7. Claude does the job with its normal skills and answers on Telegram. The awake time counts
   against the daily budget like any other wake.

Gaps (not done yet):

- Tested on the Sprite once, warm only (2026-11-25): from "remind me in 5 minutes, and again in
  10, to stretch" on Telegram, the agent used the skill to add a two-entry series and confirmed on
  Telegram. The Worker fired each at its minute, both reminders arrived on Telegram, and each entry
  was pruned from the file about 6 s later. Not yet tried: a scheduled wake on a cold Sprite.
  Before it read the skill, the agent loaded `CronCreate` (unused). That session predates the
  CLAUDE.md pointer. Unit tests: `npm test` in `worker/` and
  `uvx --with pyyaml --with tzdata pytest tests`.
- A one-off prompt is not authenticated beyond "whoever can push to the home repo": the owner and
  the agent. See "Security notes".
- Cloud scheduled tasks and a `/notify` route (another way to schedule work) are not started.
- A time inside the hour skipped by the spring clock change (01:00 to 01:59 in Dublin) doesn't fire
  that day. A time repeated in autumn fires once.
- If Claude is busy when a task is pasted, it relies on Claude Code queuing the submitted prompt
  until the current turn ends. This hasn't been tested on the Sprite.
- A task is removed from the queue once pasted, whether or not the transcript shows it arrived
  (the log says which). It is never pasted twice, but it can be lost.

## Data access

What the agent can reach, and how it gets the credential. The agent's own guide to these is the
"Data access" section of the home repo's CLAUDE.md: one short note per source (endpoint shape and
how to present the result) instead of a skill each. The owner's laptop skills stay as they are
for the Mac.

**Decision (2026-11-25):** every API that takes a key goes through a **Sprites gateway connector**,
so no key is stored on the Sprite and a key can't leak into a transcript or a reply. Each connector
is restricted to Sprites whose names match the agent's prefix. The one API that doesn't fit (Garmin, which logs in
with a username and password) runs on a **token file** copied from the Mac, so the password never
reaches the Sprite. No 1Password on the Sprite, no env file.

| Source | How the Sprite gets in | Credential on the Sprite | If it leaked |
|---|---|---|---|
| Google Places (`google-places`), incl. photos | `custom_api` connector, `X-Goog-Api-Key` | None | Charges to the Maps key; the key is restricted to Maps Platform APIs |
| Google Weather (`google-weather`) | `custom_api` connector, same key | None | As above |
| Google Routes (`google-routes`), for directions | `custom_api` connector, same key | None | As above |
| Gemini | managed connector | None | Prepaid credits |
| Kagi | managed connector | None | Kagi billing |
| GitHub | OAuth connector (`repo`, `read:org`) | None | The owner's repos |
| Gmail, Calendar, Drive | claude.ai connectors | The Sprite's Claude login | The owner's mail, calendar and files |
| Garmin | `agent-home/tools/garmin_query.py` | `~/.garth/garmin_tokens.json` (mode 600) | Read and change the owner's Garmin data until the tokens are revoked; not the password |
| OpenLibrary, web pages | Plain HTTPS | None | n/a |

All of these were tested from the Sprite on 2026-11-25. Weather: current conditions and daily
forecast. Routes: `computeRoutes` for driving and transit; the API is POST only, so the
dashboard's GET test can't check it. Places photos: the `media` call with `skipHttpRedirect=true`
returns a `photoUri` with no key in it. Garmin: the Mac and the Sprite used the same token file
one after the other, and neither stopped the other working.

**Garmin tokens.** Created on the Mac by an interactive login with MFA (the laptop garmin skill's
setup). To install or refresh them on the Sprite:

```sh
sprite -s my-agent exec -- bash -c 'umask 077 && mkdir -p ~/.garth && cat > ~/.garth/garmin_tokens.json' < ~/.garth/garmin_tokens.json
```

When they expire the script exits with an authentication error and the agent tells the owner; log in
again on the Mac and re-copy. To cut the Sprite off, delete the file there (the tokens stay valid
until they expire, so also change the Garmin password if it might have leaked).

**Not on the Sprite, on purpose:** Duffel and the weekly brief (both skills kept to the laptop),
OpenAI, Anthropic and OpenRouter keys (Gemini covers this), restic and Backblaze, ntfy
(notifications are undecided). The laptop's 1Password service account is never given to the
Sprite.

## Setup (what has been done by hand so far)

The agent runs on a second Sprite, rebuilt on 2026-11-26 after the original got stuck cold (see
"Known issues"). Commands below call it `my-agent`. On the Sprite: Claude Code logged in with a
claude.ai account (the Sprite's
default `permissions.defaultMode` is `bypassPermissions`), Bun, the
`telegram@claude-plugins-official` plugin, bot token in `~/.claude/channels/telegram/.env` (mode 600),
the allowlist paired via `/telegram:access` and the DM policy set to `allowlist`. After saving the
token, restart Claude with `--channels plugin:telegram@claude-plugins-official` (and reconnect the
plugin in `/mcp` if needed) before DMing the bot for a pairing code. The home repo cloned with its own write deploy key
(so the agent can push its CLAUDE.md) and Obsidian Headless Sync set up, following the home repo's
README. An older git checkout of the vault and its deploy key were removed on 2026-11-24.
Gateway connectors and Garmin tokens: see "Data access".

To deploy the waker (done on 2026-11-23). Note: Cloudflare says a new cron trigger can take up to 15
minutes to propagate; the first run here came about 13 minutes after deploy, so a message sent in that
window waits (it stays queued on Telegram).

1. `./scripts/deploy-sprite.sh` (also installs the keepalive hook; restart Claude to load it)
2. Create a random wake secret at `~/.config/agent/wake-secret` on the Sprite (mode 600).
3. Register the handler as a Sprite service on the HTTP port:
   `sprite-env services create wake --cmd python3 --args /home/sprite/agent/wake-handler.py --http-port 8080`
4. Make the Sprite URL reachable by Cloudflare: `./scripts/wake-url.sh on`. See "Security notes" for
   what that exposes.
5. In `worker/`: `npm install`, then `npx wrangler secret put` for `TELEGRAM_BOT_TOKEN`,
   `ALLOWED_USER_ID`, `WAKE_SECRET` and `GITHUB_TOKEN` (a fine-grained token with read-only
   Contents access to the home repo only), and `npx wrangler deploy`. `WAKE_URL` is a var in `wrangler.toml`.
   The `STATE` KV namespace has no id in `wrangler.toml`; the first deploy creates and links it.

## Security notes

- The Worker can only wake the Sprite; it holds no Sprites API token. The Sprites org token is never
  stored outside the CLI keyring.
- **The Sprite URL is public.** Sprites only offer two URL modes (org-token-only or public); there is no
  IP allowlist, and the Sprite cannot change its own URL setting. The handler rejects any request
  without `X-Wake-Secret` (constant-time compare on bytes), but **any request still wakes the
  Sprite**, and that awake time is not counted in the daily budget. The hostname is not secret
  (certificate transparency logs list it).
  - **Why not an org token instead:** a Sprites token can run commands on the Sprite, and the Sprite
    holds the Claude login, the repo deploy key and the bot token. A leaked token would be much worse
    than a stranger costing a little compute.
  - **Detection:** the handler counts requests that fail the secret check. At 10 in 10 minutes it sends
    an alert on Telegram (at most once per 6 h) with the source address and the kill command.
    Rejected hits are deliberately not charged to the awake budget: that would let a stranger exhaust
    it and lock the owner out.
  - **Kill switch:** `./scripts/wake-url.sh off` makes the URL token-only (the waker then stops working
    until `./scripts/wake-url.sh on`). The card limit is the final cap.
  - **Rotation:** `./scripts/rotate-wake-secret.sh`.
- **Scheduled prompts:** anything that can push to the home repo's `schedule.yaml` can make the agent
  run a prompt later, with nobody watching. Today that's the owner and the agent itself (deploy key).
  So a prompt-injected agent could plant a delayed instruction. The `schedule-task` skill tells the
  agent to schedule only what the owner asked for in their own messages. The file is visible to the
  owner on GitHub, and every change is a commit. The Worker's `GITHUB_TOKEN` is read-only on that one repo:
  if it leaked, it would expose CLAUDE.md and the schedule, nothing more.
- API keys stay with the gateway connectors (see "Data access"). The only data credential on the
  Sprite itself is the Garmin token file.
- With Headless Sync the Sprite holds an Obsidian login that can read and change the whole vault
  (minus the folders excluded in `ob sync-config`). Obsidian Sync's version history is the undo.
- Telegram input goes straight into an agent that can change the vault (through Sync) and push to
  the home repo, and runs with
  permissive permission settings. The channel plugin drops senders who are not on the allowlist, and
  the wake script applies the same allowlist when it re-injects messages.
- Photos and files are not recovered by the wake script after a cold start (text only).

### If the Sprite's secrets leak

Two combinations matter most: the Claude login, which reaches Gmail, Calendar and Drive, and the wake secret plus the
deploy key, which let an attacker give the agent prompts. Work from the top:

1. **Stop the agent taking orders.** `./scripts/wake-url.sh off` (no more wakes, scheduled or
   otherwise), then `sprite -s my-agent exec -- tmux kill-server` (stops Claude and vault sync).
2. **Claude account.** On claude.ai, sign out all sessions, and disconnect the Gmail, Calendar and
   Drive connectors until the rest is done. In Gmail, check Sent, filters and forwarding rules (an
   attacker's favourite place to persist), and the Google account's security page for new devices.
3. **Wake secret.** `./scripts/rotate-wake-secret.sh`.
4. **Home repo deploy key.** Delete it under the repo's Settings → Deploy keys. Read the recent
   commits to `CLAUDE.md`, `schedule.yaml` and `.claude/skills/`, and revert anything the owner and the
   agent didn't write. Add a new key only when the Sprite is trusted again.
5. **Telegram bot token.** `/revoke` in BotFather, then put the new token in
   `~/.claude/channels/telegram/.env` on the Sprite and in the Worker
   (`npx wrangler secret put TELEGRAM_BOT_TOKEN` in `worker/`). Be wary of any recent bot message that
   asked you to sign in or click a link.
6. **Obsidian.** Change the Obsidian account password and sign out other sessions. Check the vault's
   version history for edits.
7. **Garmin.** Change the password and delete `~/.garth/garmin_tokens.json` on the Sprite. Refresh the
   tokens from the Mac afterwards (see "Data access").
8. **Gateway connectors.** The keys never left the gateway, but if the agent might have been driven
   (step 1 came late), check the Maps and Gemini billing and recent activity on GitHub.
9. **Then:** if anything suggests a shell on the Sprite, not just a copied file, destroy the Sprite
   and rebuild it from "Setup" rather than cleaning it. Only then `./scripts/wake-url.sh on`.

## Known issues / next

- The "Claude is ready" check in `wake.py` fires early (about 2 s after start, which is why it adds a
  3 s settle before opening the plugin gate). If the log ever shows "NOT delivered, injecting" after a
  cold start, the gate opened too early.
- Tested on the Sprite: the keepalive hook extends the hold; a cold start through the Worker with the
  plugin gate; a message sent **during** startup (see below); a warm wake with the TCP timeouts in
  place (frozen about 100 s only; a long freeze has not been re-tested); the unauthorised-request
  alert; secret rotation; every data source in "Data access". Not yet tested: the budget 429 / KV
  pause, and a scheduled wake on a cold Sprite (warm worked; see "Scheduled wakes").
- On 2026-11-26 a scheduled task on a cold Sprite did not run: Claude was not ready within 150 s, so
  `wake.py` gave up and the Sprite slept until the next message. `wake.py` now saves the tmux screen
  to `~/.agent/screens/` (newest 10 kept), restarts Claude if its session is gone, waits 240 s more,
  and if Claude is still not ready tells the owner on Telegram which tasks are waiting. The cause of the
  slow start is not known yet; the next saved screen should show it.
- The Sprite's Claude Code updates itself; the running session can lag a version behind until it is
  restarted.
- On 2026-11-26 the original Sprite stopped waking: `exec`, sessions and its URL
  timed out, the API kept it `cold`, and the dashboard's Restart was rejected ("conflict or unmet
  precondition"). A fresh throwaway Sprite worked, so the fault was specific to that one Sprite. It
  was rebuilt as a new Sprite (new wake secret and deploy key; the old deploy key was deleted;
  Claude's conversation history was not carried over). The old Sprite was then deleted. If a Sprite
  gets stuck like this again, a throwaway `sprite create` + `exec` tells you whether it's that Sprite
  or Sprites in general.
- The first cold start on the rebuilt Sprite logged "NOT delivered, injecting": the plugin didn't pick
  up the waiting message within 20 s, and the wake script's fallback delivered it instead (the agent
  replied). Watch whether this repeats.

### Testing the cold-start race

A real startup is over in about 5 s, too short to send a message into it. To widen the window, run
`wake.py` by hand on a cold Sprite with test knobs, then send a Telegram message during the window:

```sh
sprite -s my-agent exec -- env AGENT_GATE_MAX_S=75 MCP_TIMEOUT=90000 WAKE_GATE_EXTRA_S=45 \
  /home/sprite/agent/wake.py
```

`WAKE_GATE_EXTRA_S` keeps the plugin gate closed that many extra seconds; `AGENT_GATE_MAX_S` lifts the
shim's 25 s cap above it, and `MCP_TIMEOUT` (ms) stops Claude giving up on the held-back plugin.
Expected log: `N message(s) arrived during startup (held back by the gate)`, then `plugin released`,
then `cold start done` within a second or two and **no** `NOT delivered, injecting`. Result on
2026-11-24: the message was held by Telegram, delivered by the plugin once the gate opened, and
Claude replied.

Next:

- Scheduled work while the Sprite sleeps: Worker-timed wakes are in (see "Scheduled wakes" for
  what is left); cloud scheduled tasks with a `/notify` route are not started.
- Limit what a prompt-injected agent can reach (egress policy, transcript hygiene).
- Let the agent test, merge and deploy changes to itself.

## Spend

Fly.io has no spend cap or billing alerts on Pay As You Go, so cost is bounded in two layers:

- **Payment card:** the Fly.io org is billed to a virtual card with a monthly limit. Usage is billed in
  arrears (the invoice is finalised at month end), so the limit caps what Fly can charge, not what
  accrues: a runaway month would still be owed after a declined charge.
- **Daily awake budget:** `wake.py` counts the minutes it holds the Sprite awake (default 480 per UTC day;
  override with `~/.config/agent/daily-budget-minutes`), including hook extensions. When it is used
  up, holds stop being extended, `wake.py` sends one Telegram notice, the handler answers 429, and
  the Worker stops calling until 00:00 UTC (every request wakes the Sprite, even a refused one).
  Messages stay queued on Telegram for up to 24 h. State is in `~/.agent/budget.json`.
- That last 429 request still wakes the Sprite once. If the agent session was frozen (warm), the
  plugin may deliver that one message and Claude may start answering before the Sprite sleeps.
- The budget guards against our own bugs (a wake loop, a hold that never ends), not a compromise: a
  shell on the Sprite can edit `budget.json` or keep it awake on its own. For scale (Nov 2026 rates,
  $0.0385/CPU-hour, $0.021875/GB-hour RAM): a full 240-minute day cost about $0.11, so the 480-minute
  cap is about $0.25 a day; normal use awake 24/7 would be about $20–25 a month; a Sprite pegged at
  8 CPU / 16 GB would be about $16 a day. The defence against that is limiting what the agent can reach
  (see "Known issues / next").

Cloudflare needs no cap: the Workers Free plan has no overage billing and this Worker makes about 1,440
invocations a day against a 100,000 limit.
