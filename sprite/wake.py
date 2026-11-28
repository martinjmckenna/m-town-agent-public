#!/usr/bin/env python3
"""Wake the agent: hold the Sprite awake, (re)start Claude if it is gone, and redeliver any
Telegram messages the channel plugin may have swallowed while Claude was still starting.

Why the gate: after a cold start the Telegram plugin polls (and acknowledges) queued messages
before Claude Code is ready to receive channel events, so they are lost. So on a cold start we
hold the plugin back (shim/bun waits on a gate file) until Claude is ready; Telegram keeps every
message queued meanwhile, and the plugin delivers them once released.

Safety net: we also peek at the queue (getUpdates without an offset acknowledges nothing) before
and after Claude starts, then check Claude's transcript and paste in anything the plugin still
did not deliver.

Scheduled tasks: wake-handler.py queues {"task", "prompt"} from the Worker in
~/.agent/tasks. Once the session is up (warm or cold) we paste each one in the same way, marked
as a scheduled task rather than a message from the owner.

Idempotent: safe to call repeatedly (a lock prevents overlapping runs).
"""
import datetime
import fcntl
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request

from common import (HERE, HOME, STATE, WORKDIR, allowed_ids, bot_token, budget_exhausted,
                    budget_lock, daily_cap_minutes, hold, hold_plugin, load_budget, log,
                    release_plugin, save_budget, send_message, sh, spooled_tasks, tune_tcp,
                    wait_vault_pulled)

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Europe/Dublin")  # the schedule's time zone (worker/src/schedule.ts)
except Exception:  # no tzdata: fall back to the Sprite's own zone
    LOCAL_TZ = None

# Claude Code keys transcripts by working directory, with "/" turned into "-".
TRANSCRIPTS = HOME / ".claude/projects" / str(WORKDIR).replace("/", "-")
HOLD_MINUTES = 10  # the keepalive hook extends this while Claude is working or replying
# After Claude's input box appears, before the plugin is let go. WAKE_GATE_EXTRA_S is a test knob
# that keeps the gate closed longer, to simulate a message arriving mid-startup; to use it also
# set AGENT_GATE_MAX_S (shim) above it and MCP_TIMEOUT (ms) above that, or Claude/the shim give up.
READY_SETTLE_S = 3 + float(os.environ.get("WAKE_GATE_EXTRA_S", "0"))
DELIVERY_WAIT_S = 20  # how long to give the plugin to deliver before re-injecting
TASK_LOCK_WAIT_S = 240  # a task that finds another wake.py running waits this long for it
# A cold start is normally ready in about 5 s. If it is not ready in wait_ready's 150 s, wait this
# much longer (restarting Claude first if its tmux session is gone) before giving up.
RETRY_READY_S = 240
SCREENS = STATE / "screens"  # tmux screen captures from cold starts that were not ready in time
SCREENS_KEEP = 10


def notify_budget_once():
    with budget_lock():
        b = load_budget()
        if b["notified"]:
            return
        b["notified"] = True
        save_budget(b)
    chat_id = next(iter(sorted(allowed_ids())), None)
    if not chat_id:
        return
    try:
        send_message(chat_id, f"Daily awake-time budget ({daily_cap_minutes()} min) used up. I won't "
                              f"wake again until 00:00 UTC. Your messages stay queued on Telegram "
                              f"(up to 24 h).")
    except Exception as e:
        log(f"budget notice failed: {type(e).__name__}")


def tmux_alive():
    return sh("tmux", "has-session", "-t", "agent").returncode == 0


def start_vault_sync():
    """Start Obsidian Headless Sync in its own tmux session if it is not running (a no-op if `ob`
    or the vault is not set up). The session pulls once, then syncs continuously."""
    log(sh(str(HERE / "start-vault-sync.sh")).stdout.strip())


def peek_pending():
    """Queued messages from allowlisted senders. Acknowledges nothing."""
    url = (f"https://api.telegram.org/bot{bot_token()}/getUpdates?"
           + urllib.parse.urlencode({"limit": 100, "timeout": 0}))
    try:
        data = json.load(urllib.request.urlopen(url, timeout=15))
    except Exception as e:  # 409 = a poller is active; anything else = transient
        log(f"peek failed: {type(e).__name__}")
        return []
    allowed = allowed_ids()
    out = []
    for u in data.get("result", []):
        m = u.get("message") or {}
        if str(m.get("from", {}).get("id")) in allowed:
            out.append({
                "update_id": u["update_id"],
                "chat_id": m["chat"]["id"],
                "message_id": m["message_id"],
                "text": m.get("text") or m.get("caption") or "",
                "date": m.get("date"),
            })
    return out


def pane():
    return sh("tmux", "capture-pane", "-t", "agent", "-p", "-S", "-40").stdout


def wait_ready(timeout=150):
    """Claude is ready when its input box and footer are on screen."""
    end = time.time() + timeout
    while time.time() < end:
        p = pane()
        if "❯" in p and ("auto mode" in p or "shift+tab" in p or "? for shortcuts" in p):
            return True
        time.sleep(2)
    return False


def save_screen(label):
    """Save what is on Claude's tmux screen (with scrollback) so a slow or stuck start can be
    diagnosed afterwards. Keeps the newest SCREENS_KEEP captures. Returns the file, or None."""
    try:
        SCREENS.mkdir(exist_ok=True)
        out = SCREENS / f"{time.strftime('%Y%m%d-%H%M%S')}-{label}.txt"
        r = sh("tmux", "capture-pane", "-t", "agent", "-p", "-S", "-200")
        out.write_text(r.stdout if r.returncode == 0 else f"(no agent tmux session: {r.stderr.strip()})\n")
        for old in sorted(SCREENS.glob("*.txt"))[:-SCREENS_KEEP]:
            old.unlink(missing_ok=True)
        log(f"screen saved to {out}")
        return out
    except Exception as e:
        log(f"screen capture failed: {type(e).__name__}: {e}")
        return None


def retry_ready():
    """Second chance for a cold start that was not ready in time: save the screen, restart Claude
    if its session is gone, keep the Sprite held and wait RETRY_READY_S more."""
    save_screen("not-ready")
    if not tmux_alive():
        log("agent session gone; starting it again")
        log(sh(str(HERE / "start-agent.sh")).stdout.strip())
    hold(HOLD_MINUTES)
    log(f"waiting up to {RETRY_READY_S}s more for claude")
    if wait_ready(timeout=RETRY_READY_S):
        log("claude ready (late)")
        return True
    notify_tasks_stuck(save_screen("never-ready"))
    return False


def notify_tasks_stuck(screen):
    """Tell the owner that queued scheduled tasks could not run. They stay queued (until they expire)
    and run on the next wake, which any Telegram message triggers."""
    tasks = spooled_tasks()
    chat_id = next(iter(sorted(allowed_ids())), None)
    if not tasks or not chat_id:
        return
    names = ", ".join(t["task"] for _, t in tasks)
    try:
        send_message(chat_id, f"Scheduled task(s) {names} could not run: Claude did not start on a cold "
                              f"wake. They stay queued for up to 2 h; send me any message to wake me "
                              f"and run them. Screen saved to {screen or 'nowhere (capture failed)'}.")
    except Exception as e:
        log(f"stuck-task notice failed: {type(e).__name__}")


def _line_time(line):
    try:
        ts = json.loads(line).get("timestamp")
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def recent_transcript_lines(since):
    """Raw JSONL lines of the newest transcript written at or after `since` (epoch seconds)."""
    files = sorted(TRANSCRIPTS.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return []
    lines = files[0].read_text(errors="replace").splitlines()
    return [ln for ln in lines if (t := _line_time(ln)) is not None and t >= since]


def delivered(msg, lines):
    """Did this Telegram message reach Claude? Looks only at transcript lines from this wake, so
    short texts like "ok" cannot match an older conversation."""
    id_pat = re.compile(rf"message_id\W{{1,8}}{msg['message_id']}\b")
    needles = []
    if msg["text"]:
        once = json.dumps(msg["text"], ensure_ascii=False)[1:-1]  # as JSON.stringify writes it
        needles = [once, json.dumps(once, ensure_ascii=False)[1:-1]]  # and if nested once more
    return any(id_pat.search(ln) or any(n in ln for n in needles) for ln in lines)


def merge_pending(first, second):
    """Union of two copies of the queue, by update_id, oldest first."""
    by_id = {m["update_id"]: m for m in first}
    by_id.update({m["update_id"]: m for m in second})
    return [by_id[k] for k in sorted(by_id)]


def wait_for_delivery(pending, since, timeout=None):
    """Poll the transcript until every message has reached Claude. Returns the ones that did not
    within `timeout` seconds (default DELIVERY_WAIT_S)."""
    end = time.time() + (DELIVERY_WAIT_S if timeout is None else timeout)
    missing = list(pending)
    while True:
        lines = recent_transcript_lines(since)
        missing = [m for m in missing if not delivered(m, lines)]
        if not missing or time.time() >= end:
            return missing
        time.sleep(1)


def paste(body):
    """Type `body` into Claude's input box (bracketed paste, so newlines stay in one prompt) and
    submit it. If Claude is busy, Claude Code queues it until the current turn ends."""
    sh("tmux", "set-buffer", "-b", "wake", body)
    sh("tmux", "paste-buffer", "-p", "-b", "wake", "-t", "agent")
    time.sleep(1)
    sh("tmux", "send-keys", "-t", "agent", "Enter")


def inject(msg):
    stamp = time.strftime("%H:%M", time.localtime(msg["date"] or time.time()))
    body = (f"(Telegram message from the owner sent at {stamp} while the agent was asleep; the "
            f"channel did not deliver it. Answer it with the telegram reply tool, "
            f"chat_id={msg['chat_id']}, message_id={msg['message_id']}.)\n{msg['text']}"
            if msg["text"] else
            f"(Telegram message from the owner at {stamp} arrived while the agent was asleep. It had no "
            f"text, only an attachment that could not be recovered. Tell them on Telegram, chat_id={msg['chat_id']}.)")
    paste(body)


def local_hhmm(ts):
    return datetime.datetime.fromtimestamp(ts, LOCAL_TZ).strftime("%H:%M")


def task_header(task):
    return f"[Scheduled task {task['task']} at {local_hhmm(task['received_at'])}, not a message from the owner]"


def task_body(task, chat_id):
    report = (f"\n(Send the result to the owner with the telegram reply tool, chat_id={chat_id}.)"
              if chat_id else "")
    return f"{task_header(task)} {task['prompt']}{report}"


def prune_schedule(fired):
    """Remove the one-off entries that just ran from schedule.yaml in agent-home (and any stale
    ones), so the file only shows what is still to come. Runs schedule.py, which commits and
    pushes. A failure is logged and changes nothing else: the Worker fires each slot only once,
    so a leftover entry is untidy, not harmful, and the next prune catches it."""
    uv = shutil.which("uv") or "/.sprite/bin/uv"
    cmd = [uv, "run", "--quiet", "--script", str(HERE / "schedule.py"), "prune", "--fired", *fired]
    try:
        r = sh(*cmd, timeout=120)
        log(f"schedule: {(r.stdout or r.stderr).strip()[-300:]}")
    except Exception as e:
        log(f"schedule prune failed: {type(e).__name__}: {e}")


def run_tasks(since):
    """Paste every queued task into the session, oldest first, and check each one reached the
    transcript. Each task is removed from the queue once pasted (it is never pasted twice).
    Then prune the ones that ran from schedule.yaml."""
    tasks = spooled_tasks()
    if not tasks:
        return
    try:
        _paste_tasks(tasks, since)
    finally:
        prune_schedule([t["task"] for _, t in tasks])


def _paste_tasks(tasks, since):
    chat_id = next(iter(sorted(allowed_ids())), None)
    for path, task in tasks:
        log(f"task {task['task']}: injecting")
        paste(task_body(task, chat_id))
        path.unlink(missing_ok=True)
        header = json.dumps(task_header(task), ensure_ascii=False)[1:-1]
        end = time.time() + DELIVERY_WAIT_S
        while not any(header in ln for ln in recent_transcript_lines(since)):
            if time.time() >= end:
                log(f"task {task['task']}: not seen in the transcript (Claude may be busy; it "
                    f"stays in the input box or queue)")
                break
            time.sleep(1)
        else:
            log(f"task {task['task']}: delivered")
        time.sleep(2)


def take_lock(lock):
    """Only one wake.py at a time. A plain wake gives up if one is running (that run handles
    everything); a queued task waits for it, because the running one may be past its task check."""
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        pass
    if not spooled_tasks():
        log("wake already running")
        return False
    log("wake already running; a task is queued, waiting for it")
    end = time.time() + TASK_LOCK_WAIT_S
    while time.time() < end:
        time.sleep(2)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            pass
    log("gave up waiting for the other wake; task stays queued for the next wake")
    return False


def main():
    lock = open(STATE / "wake.lock", "w")
    if not take_lock(lock):
        return
    if changed := tune_tcp():
        log(f"tcp timeouts set: {', '.join(changed)}")
    if budget_exhausted() or not hold(HOLD_MINUTES):
        log(f"daily budget of {daily_cap_minutes()} min used; not waking")
        notify_budget_once()
        return
    if tmux_alive():
        log("warm: agent session present; the plugin will fetch queued messages itself")
        start_vault_sync()  # normally still running (it resumes on its own); restarts it if not
        if spooled_tasks():
            if not wait_ready(timeout=30):
                log("warm: input box not found; pasting the task(s) anyway")
            run_tasks(time.time() - 5)
        return

    log("cold: agent session missing")
    started_at = time.time() - 5
    # Keep the Telegram plugin from polling until Claude can receive channel events:
    # shim/bun waits on this gate, so Telegram holds every message in the meantime.
    hold_plugin()
    gate_made = time.time()
    # Sync the vault while Claude starts, so edits made on the phone while the Sprite slept are
    # there before the first message reaches Claude.
    start_vault_sync()
    try:
        pending = peek_pending()
        log(f"copied {len(pending)} pending message(s)")
        log(sh(str(HERE / "start-agent.sh")).stdout.strip())
        ready = wait_ready()
        if ready:
            log("claude ready")
            time.sleep(READY_SETTLE_S)
            # Messages that arrived during startup: the plugin is still held back, so copy again.
            before = len(pending)
            pending = merge_pending(pending, peek_pending())
            if len(pending) != before:
                log(f"{len(pending) - before} message(s) arrived during startup (held back by the gate)")
            # The first sync is usually done by now. If not, wait a little, but not past the
            # shim's gate limit (AGENT_GATE_MAX_S, 25 s from the gate). A slow sync carries on.
            if not wait_vault_pulled(gate_made + 20):
                log("vault: first sync still running; releasing the plugin anyway")
    finally:
        release_plugin()
    if not ready:
        log("claude not ready after 150s; plugin released anyway")
        ready = retry_ready()
    if not ready:
        log("claude never became ready")
        return
    log(f"plugin released; waiting up to {DELIVERY_WAIT_S}s for {len(pending)} message(s)")
    hold(HOLD_MINUTES)
    for msg in wait_for_delivery(pending, started_at):
        log(f"update {msg['update_id']}: NOT delivered, injecting")
        inject(msg)
        time.sleep(2)
    run_tasks(started_at)
    log("cold start done")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"error: {type(e).__name__}: {e}")
        sys.exit(1)
