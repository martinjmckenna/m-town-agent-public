"""Shared helpers for the Sprite-side scripts: paths, logging, the daily awake budget, the
Tasks API hold, scheduled tasks, and Telegram access."""
import contextlib
import fcntl
import json
import pathlib
import re
import subprocess
import time
import urllib.parse
import urllib.request

HOME = pathlib.Path.home()
STATE = HOME / ".agent"
STATE.mkdir(exist_ok=True)
CONFIG = HOME / ".config/agent"
CHAN = HOME / ".claude/channels/telegram"
HERE = pathlib.Path(__file__).resolve().parent
# Claude's working directory: the agent's home repo (keep in step with start-agent.sh).
WORKDIR = HOME / "agent-home"
VAULT = WORKDIR / "vault"  # Obsidian vault, kept in sync by Obsidian Headless (`ob`)

LOG_FILE = STATE / "wake.log"
LOG_MAX_BYTES = 1_000_000

BUDGET_FILE = STATE / "budget.json"
BUDGET_LOCK = STATE / "budget.lock"
DEFAULT_DAILY_MINUTES = 480  # override: echo 240 > ~/.config/agent/daily-budget-minutes


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        if LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
    except OSError:
        pass
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def sh(*args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)


@contextlib.contextmanager
def file_lock(path):
    """Exclusive advisory lock on `path` (created if missing) for the duration of the block."""
    with open(path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


# --- unauthorised requests to the public wake URL -----------------------------------

SPRITE_NAME = "my-agent"
URL_PRIVATE_CMD = f"sprite -s {SPRITE_NAME} config update --url-auth sprite"
URL_PUBLIC_CMD = f"sprite -s {SPRITE_NAME} config update --url-auth public"
ABUSE_FILE = STATE / "unauthorised.json"
ABUSE_WINDOW_S = 600  # count requests over this sliding window
ABUSE_THRESHOLD = 10  # ...and alert when there are this many
ABUSE_COOLDOWN_S = 6 * 3600  # at most one alert per cooldown


def note_unauthorised(source, now=None):
    """Record a request that failed the wake secret check (any request wakes the Sprite, and the
    awake budget does not count it). Returns alert text when the recent rate crosses the
    threshold, at most once per cooldown; otherwise None."""
    now = time.time() if now is None else now
    with file_lock(STATE / "unauthorised.lock"):
        try:
            d = json.loads(ABUSE_FILE.read_text())
        except (OSError, ValueError):
            d = {}
        hits = [h for h in d.get("hits", []) if now - h[0] < ABUSE_WINDOW_S]
        hits.append([now, source or "unknown"])
        d["hits"] = hits[-200:]
        alert = None
        last = d.get("alerted_at")
        if len(hits) >= ABUSE_THRESHOLD and (last is None or now - last > ABUSE_COOLDOWN_S):
            d["alerted_at"] = now
            sources = sorted({s for _, s in hits})[:5]
            alert = (f"{len(hits)} requests without the wake secret hit the Sprite's public URL in "
                     f"{ABUSE_WINDOW_S // 60} min (from {', '.join(sources)}). Each one wakes the "
                     f"Sprite, and the awake budget does not count it. If this isn't you, make the "
                     f"URL private from your Mac:\n{URL_PRIVATE_CMD}\n"
                     f"The waker stops working until you re-enable it:\n{URL_PUBLIC_CMD}")
        tmp = ABUSE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(ABUSE_FILE)
    return alert


# --- holding the Telegram plugin back on a cold start ---------------------------------------

PLUGIN_GATE = STATE / "plugin-gate"  # shim/bun waits while this exists (and is under 25 s old)


def hold_plugin():
    PLUGIN_GATE.write_text(str(time.time()))


def release_plugin():
    PLUGIN_GATE.unlink(missing_ok=True)


# --- Obsidian vault sync -----------------------------------------------------------------

VAULT_PULLED = STATE / "vault-pulled"  # start-vault-sync.sh touches this after its first sync


def wait_vault_pulled(deadline):
    """Wait until start-vault-sync.sh's first one-off sync has finished, or `deadline` (epoch s).
    Returns True if it finished. If it has not, it keeps running; nothing is killed."""
    while not VAULT_PULLED.exists():
        if time.time() >= deadline:
            return False
        time.sleep(0.5)
    return True
# --- scheduled tasks ------------------------------------------------------------
#
# The Worker can POST {"task": <name>, "prompt": <text>} to /wake. The handler validates it (only
# after the secret check) and drops it in TASKS; wake.py pastes it into the Claude session once
# the session is up, then deletes the file. A task wakes the Sprite like a Telegram message does
# and is charged to the same daily budget.

TASKS = STATE / "tasks"
TASK_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
MAX_BODY_BYTES = 4096
MAX_PROMPT_CHARS = 2000
TASK_MAX_AGE_S = 2 * 3600  # older spooled tasks are dropped, not run late
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")  # keeps \t and \n; no escapes into tmux


def parse_task(raw):
    """Validate a /wake body. An empty body is a plain wake (None). Otherwise returns
    {"task", "prompt"}, or raises ValueError saying what is wrong."""
    if not raw or not raw.strip():
        return None
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError("body too large")
    try:
        d = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("body is not JSON") from None
    if not isinstance(d, dict):
        raise ValueError("body is not an object")
    task, prompt = d.get("task"), d.get("prompt")
    if not isinstance(task, str) or not TASK_NAME_RE.fullmatch(task):
        raise ValueError("bad task name")
    if not isinstance(prompt, str):
        raise ValueError("prompt missing")
    prompt = _CONTROL.sub("", prompt.replace("\r\n", "\n")).strip()
    if not prompt or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError("prompt empty or too long")
    return {"task": task, "prompt": prompt}


def spool_task(task, now=None):
    """Queue a validated task for wake.py. Returns the file written."""
    now = time.time() if now is None else now
    TASKS.mkdir(exist_ok=True)
    path = TASKS / f"{now:.6f}-{task['task']}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({**task, "received_at": now}))
    tmp.replace(path)
    return path


def spooled_tasks(now=None):
    """Queued tasks, oldest first, as (path, task). Drops (and logs) ones that are unreadable or
    older than TASK_MAX_AGE_S."""
    now = time.time() if now is None else now
    out = []
    for p in sorted(TASKS.glob("*.json")) if TASKS.exists() else []:
        try:
            t = json.loads(p.read_text())
            age = now - float(t["received_at"])
            if not (isinstance(t["task"], str) and isinstance(t["prompt"], str)):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            log(f"task file {p.name} unreadable; dropped")
            p.unlink(missing_ok=True)
            continue
        if age > TASK_MAX_AGE_S:
            log(f"task {t['task']} is {age / 60:.0f} min old; dropped")
            p.unlink(missing_ok=True)
            continue
        out.append((p, t))
    return out


# --- daily awake budget -------------------------------------------------------------------

def daily_cap_minutes():
    try:
        return int((CONFIG / "daily-budget-minutes").read_text().strip())
    except (OSError, ValueError):
        return DEFAULT_DAILY_MINUTES


def next_utc_midnight(now=None):
    now = time.time() if now is None else now
    return (int(now) // 86400 + 1) * 86400


@contextlib.contextmanager
def budget_lock():
    """Serialise read-modify-write of budget.json (wake.py and the keepalive hook both write)."""
    with open(BUDGET_LOCK, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load_budget():
    today = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        b = json.loads(BUDGET_FILE.read_text())
    except (OSError, ValueError):
        b = {}
    if b.get("day") != today:
        b = {"day": today, "minutes": 0.0, "held_until": 0.0, "notified": False}
    return b


def save_budget(b):
    tmp = BUDGET_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(b))
    tmp.replace(BUDGET_FILE)


def budget_exhausted():
    return load_budget()["minutes"] >= daily_cap_minutes()


def charge(b, new_until, now=None):
    """Add the awake time a hold until new_until buys (only the part not already held)."""
    now = time.time() if now is None else now
    start = max(b["held_until"], now)
    b["minutes"] += max(0.0, (new_until - start) / 60)
    b["held_until"] = max(b["held_until"], new_until)


# --- keeping the Sprite awake -------------------------------------------------------------

def _tasks_put(minutes):
    body = json.dumps({"name": "agent", "expire": f"{minutes}m"})
    base = ["curl", "-s", "--max-time", "10", "--unix-socket", "/.sprite/api.sock",
            "-H", "Content-Type: application/json"]
    out = sh(*base, "-X", "PUT", "http://sprite/v1/tasks/agent", "-d", body).stdout
    if "expires_at" not in out:
        sh(*base, "-X", "POST", "http://sprite/v1/tasks", "-d", body)


def hold(minutes, min_extension_s=0):
    """Keep the Sprite active for `minutes` from now and charge the budget for it.

    Skips the API call when the existing hold already reaches within `min_extension_s` of the
    new end (so frequent callers like hooks stay cheap). Returns False if the budget is used up.
    """
    with budget_lock():
        b = load_budget()
        if b["minutes"] >= daily_cap_minutes():
            return False
        new_until = time.time() + minutes * 60
        if new_until - b["held_until"] <= min_extension_s:
            return True
        charge(b, new_until)
        save_budget(b)
    _tasks_put(minutes)
    return True


# --- TCP timeouts ---------------------------------------------------------------------------

# While the Sprite is frozen, Telegram drops the plugin's idle connection, but the frozen kernel
# never learns of it. After a wake the plugin's next poll sits on the dead connection until
# Linux gives up: ~15 min of retransmits by default (tcp_retries2=15), or ~11 min of keepalive
# probes if it froze mid-long-poll. These make both give up within about a minute. They apply to
# the whole Sprite (there is no per-process knob without patching the plugin).
TCP_SETTINGS = {
    "net.ipv4.tcp_retries2": "6",          # also governs IPv6
    "net.ipv4.tcp_keepalive_intvl": "10",
    "net.ipv4.tcp_keepalive_probes": "3",
}


def tune_tcp():
    """Apply TCP_SETTINGS if they differ (needs passwordless sudo). Returns what it changed."""
    changed = []
    for key, want in TCP_SETTINGS.items():
        path = pathlib.Path("/proc/sys") / key.replace(".", "/")
        try:
            if path.read_text().strip() == want:
                continue
        except OSError:
            continue  # not Linux, or not exposed: nothing to do
        if sh("sudo", "-n", "sysctl", "-w", f"{key}={want}").returncode == 0:
            changed.append(f"{key}={want}")
        else:
            log(f"tune_tcp: could not set {key}")
    return changed


# --- Telegram -----------------------------------------------------------------------------

def bot_token():
    for line in (CHAN / ".env").read_text().splitlines():
        if line.startswith("TELEGRAM_BOT_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("no TELEGRAM_BOT_TOKEN")


def allowed_ids():
    return {str(i) for i in json.loads((CHAN / "access.json").read_text()).get("allowFrom", [])}


def send_message(chat_id, text):
    url = f"https://api.telegram.org/bot{bot_token()}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15)
