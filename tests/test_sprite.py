"""Unit tests for the Sprite scripts. Run: python3 -m pytest tests"""
import json
import os
import pathlib
import sys
import tempfile
import time

# common.py reads HOME at import time, so point it at a scratch directory first.
os.environ["HOME"] = tempfile.mkdtemp()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "sprite"))

import common  # noqa: E402
import wake  # noqa: E402


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def line(t, text):
    return json.dumps({"timestamp": iso(t), "message": {"content": text}}, ensure_ascii=False)


# --- charge / budget ----------------------------------------------------------------------

def fresh_budget():
    return {"day": "x", "minutes": 0.0, "held_until": 0.0, "notified": False}


def test_charge_counts_only_new_time():
    b = fresh_budget()
    common.charge(b, 1000 + 600, now=1000)
    assert b["minutes"] == 10
    common.charge(b, 1060 + 600, now=1060)  # one minute later: only 1 extra minute
    assert b["minutes"] == 11
    common.charge(b, 1100, now=1080)  # shorter hold than existing: free
    assert b["minutes"] == 11


def test_hold_refuses_when_exhausted(monkeypatch):
    calls = []
    monkeypatch.setattr(common, "_tasks_put", lambda m: calls.append(m))
    monkeypatch.setattr(common, "daily_cap_minutes", lambda: 15)
    common.BUDGET_FILE.unlink(missing_ok=True)
    assert common.hold(10)
    assert common.hold(10, min_extension_s=60) is True and len(calls) == 1  # skipped: no growth
    b = common.load_budget()
    b["minutes"] = 15
    common.save_budget(b)
    assert common.hold(10) is False and len(calls) == 1


def test_next_utc_midnight():
    assert common.next_utc_midnight(86400 * 3 + 5) == 86400 * 4
    assert common.next_utc_midnight(86400 * 3) == 86400 * 4


# --- delivered ----------------------------------------------------------------------------

def msg(text, mid=42):
    return {"update_id": 1, "chat_id": 7, "message_id": mid, "text": text, "date": None}


def test_short_text_in_old_lines_does_not_count():
    now = time.time()
    lines = [line(now - 3600, "ok")]
    recent = [ln for ln in lines if wake._line_time(ln) >= now - 10]
    assert not wake.delivered(msg("ok"), recent)


def test_non_ascii_text_matches():
    text = "don’t forget the café 🎉"
    raw = line(time.time(), f'<channel source="telegram">{text}</channel>')
    assert wake.delivered(msg(text), [raw])


def test_text_with_quotes_and_newlines_matches():
    text = 'say "hi"\nthen go'
    raw = line(time.time(), f"<channel>{text}</channel>")
    assert wake.delivered(msg(text), [raw])


def test_message_id_match_covers_attachments():
    raw = line(time.time(), '<channel source="telegram" message_id="42">(photo)</channel>')
    assert wake.delivered(msg("", mid=42), [raw])
    assert not wake.delivered(msg("", mid=4), [raw])  # 4 is not 42


def test_recent_transcript_lines_filters_by_time(monkeypatch, tmp_path):
    now = time.time()
    (tmp_path / "s.jsonl").write_text("\n".join([line(now - 600, "old"), "not json",
                                                 line(now, "new")]) + "\n")
    monkeypatch.setattr(wake, "TRANSCRIPTS", tmp_path)
    assert [json.loads(ln)["message"]["content"] for ln in wake.recent_transcript_lines(now - 5)] == ["new"]


# --- tune_tcp -----------------------------------------------------------------------------

def test_tune_tcp_sets_only_what_differs(monkeypatch, tmp_path):
    proc = tmp_path / "proc"
    for key, val in {"net.ipv4.tcp_retries2": "15", "net.ipv4.tcp_keepalive_intvl": "10",
                     "net.ipv4.tcp_keepalive_probes": "9"}.items():
        p = proc / key.replace(".", "/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(val + "\n")
    real_path = common.pathlib.Path
    monkeypatch.setattr(common.pathlib, "Path",
                        lambda *a: real_path(str(proc)) if a == ("/proc/sys",) else real_path(*a))
    calls = []

    class Done:
        returncode = 0

    monkeypatch.setattr(common, "sh", lambda *a, **k: calls.append(a) or Done())
    assert common.tune_tcp() == ["net.ipv4.tcp_retries2=6", "net.ipv4.tcp_keepalive_probes=3"]
    assert all(c[:3] == ("sudo", "-n", "sysctl") for c in calls) and len(calls) == 2


# --- plugin gate -----------------------------------------------------------------

import subprocess  # noqa: E402
import threading  # noqa: E402

SHIM = pathlib.Path(__file__).resolve().parents[1] / "sprite" / "shim" / "bun"


def run_shim(home, *args):
    t = time.time()
    out = subprocess.run([str(SHIM), *args], env={**os.environ, "HOME": str(home)},
                         capture_output=True, text=True, timeout=40)
    return out.stdout.strip(), time.time() - t


def fake_home(tmp_path):
    bun = tmp_path / ".bun/bin/bun"
    bun.parent.mkdir(parents=True)
    bun.write_text('#!/usr/bin/env bash\necho "real $@"\n')
    bun.chmod(0o755)
    (tmp_path / ".agent").mkdir()
    return tmp_path, tmp_path / ".agent/plugin-gate"


def test_shim_passes_through_without_gate(tmp_path):
    home, _ = fake_home(tmp_path)
    out, took = run_shim(home, "run", "start")
    assert out == "real run start" and took < 3


def test_shim_waits_for_gate_then_runs(tmp_path):
    home, gate = fake_home(tmp_path)
    gate.write_text("x")
    threading.Timer(1.5, gate.unlink).start()
    out, took = run_shim(home, "go")
    assert out == "real go" and 1.2 < took < 6


def test_shim_ignores_a_stale_gate(tmp_path):
    home, gate = fake_home(tmp_path)
    gate.write_text("x")
    old = time.time() - 60
    os.utime(gate, (old, old))
    out, took = run_shim(home, "go")
    assert out == "real go" and took < 3


def test_merge_pending_unions_by_update_id():
    a = [{"update_id": 5, "text": "a"}, {"update_id": 7, "text": "c"}]
    b = [{"update_id": 5, "text": "a"}, {"update_id": 6, "text": "b"}]
    assert [m["update_id"] for m in wake.merge_pending(a, b)] == [5, 6, 7]


def test_wait_for_delivery_returns_only_missing(monkeypatch):
    now = time.time()
    lines = [line(now, "<channel message_id=\"1\">first</channel>")]
    monkeypatch.setattr(wake, "recent_transcript_lines", lambda since: lines)
    got = wake.wait_for_delivery([msg("first", mid=1), msg("second", mid=2)], now - 5, timeout=0)
    assert [m["message_id"] for m in got] == [2]


def test_hold_and_release_plugin():
    common.hold_plugin()
    assert common.PLUGIN_GATE.exists()
    common.release_plugin()
    assert not common.PLUGIN_GATE.exists()
    common.release_plugin()  # releasing twice is fine


# --- unauthorised requests ---------------------------------------------------------

def test_alert_only_after_threshold_then_cooldown():
    common.ABUSE_FILE.unlink(missing_ok=True)
    t0 = 10_000
    alerts = [common.note_unauthorised("1.2.3.4", now=t0 + i) for i in range(common.ABUSE_THRESHOLD)]
    assert alerts[:-1] == [None] * (common.ABUSE_THRESHOLD - 1)
    assert "1.2.3.4" in alerts[-1] and common.URL_PRIVATE_CMD in alerts[-1]
    assert common.note_unauthorised("1.2.3.4", now=t0 + 20) is None  # cooldown
    later = t0 + common.ABUSE_COOLDOWN_S + 100
    for i in range(common.ABUSE_THRESHOLD - 1):
        assert common.note_unauthorised("5.6.7.8", now=later + i) is None
    assert common.note_unauthorised("5.6.7.8", now=later + 50) is not None  # fresh burst alerts again


def test_old_requests_age_out_of_the_window():
    common.ABUSE_FILE.unlink(missing_ok=True)
    for i in range(common.ABUSE_THRESHOLD - 1):
        common.note_unauthorised("a", now=1000 + i)
    assert common.note_unauthorised("a", now=1000 + common.ABUSE_WINDOW_S + 100) is None


def load_handler(secret="s3cret"):
    import importlib.util
    common.CONFIG.mkdir(parents=True, exist_ok=True)
    (common.CONFIG / "wake-secret").write_text(secret + "\n")
    spec = importlib.util.spec_from_file_location(
        "wake_handler", pathlib.Path(__file__).resolve().parents[1] / "sprite" / "wake-handler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_secret_check_never_raises_on_odd_input():
    h = load_handler()
    assert h.secret_ok("s3cret") is True
    assert h.secret_ok("nope") is False
    assert h.secret_ok("") is False
    assert h.secret_ok("sécret ☃") is False  # non-ASCII used to raise TypeError


# --- Obsidian vault sync ------------------------------------------------------------------

import shutil  # noqa: E402

import pytest  # noqa: E402

SYNC = pathlib.Path(__file__).resolve().parents[1] / "sprite" / "start-vault-sync.sh"


def test_transcripts_dir_follows_workdir():
    assert wake.TRANSCRIPTS.name == str(common.WORKDIR).replace("/", "-")


def test_wait_vault_pulled(monkeypatch, tmp_path):
    monkeypatch.setattr(common, "VAULT_PULLED", tmp_path / "vault-pulled")
    assert common.wait_vault_pulled(time.time() + 0.6) is False
    threading.Timer(0.3, common.VAULT_PULLED.touch).start()
    assert common.wait_vault_pulled(time.time() + 5) is True


def run_sync(home):
    """Run start-vault-sync.sh with a fake HOME and a private tmux server, so the test can't see or
    touch a real `vault` session."""
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
           "TMUX_TMPDIR": str(home)}
    return subprocess.run([str(SYNC)], env=env, capture_output=True, text=True, timeout=10).stdout


def wait_for(path, timeout):
    end = time.time() + timeout
    while not path.exists():
        if time.time() > end:
            return False
        time.sleep(0.1)
    return True


def test_sync_not_set_up_marks_pulled_so_wake_does_not_wait(tmp_path):
    assert "ob not installed" in run_sync(tmp_path)
    assert (tmp_path / ".agent/vault-pulled").exists()


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_sync_pulls_once_then_runs_continuously(tmp_path):
    ob = tmp_path / ".local/bin/ob"
    ob.parent.mkdir(parents=True)
    calls = tmp_path / "calls"
    # The one-off sync takes a moment; --continuous just stays up.
    ob.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n'
                  f'case "$*" in *--continuous*) exec sleep 30;; *) sleep 0.5;; esac\n')
    ob.chmod(0o755)
    vault = tmp_path / "agent-home/vault"
    vault.mkdir(parents=True)
    try:
        assert "vault sync started" in run_sync(tmp_path)
        assert "already running" in run_sync(tmp_path)
        assert not (tmp_path / ".agent/vault-pulled").exists()  # first sync still going
        assert wait_for(tmp_path / ".agent/vault-pulled", 5)
        time.sleep(0.5)
        assert calls.read_text().splitlines() == [f"sync --path {vault}",
                                                  f"sync --continuous --path {vault}"]
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True,
                       env={**os.environ, "TMUX_TMPDIR": str(tmp_path)})
# --- scheduled tasks --------------------------------------------------------------

import pytest  # noqa: E402


def task_json(**kw):
    return json.dumps({"task": "heartbeat", "prompt": "check things", **kw}).encode()


def test_parse_task_plain_wake_and_valid_task():
    assert common.parse_task(b"") is None
    assert common.parse_task(b"  \n") is None
    assert common.parse_task(task_json()) == {"task": "heartbeat", "prompt": "check things"}


def test_parse_task_strips_control_characters():
    got = common.parse_task(task_json(prompt="a\x1b[2Jb\r\nc\td\x00"))
    assert got["prompt"] == "a[2Jb\nc\td"  # ESC, CR and NUL gone


@pytest.mark.parametrize("raw", [
    b"not json", b"[1, 2]", b'"str"', b"\xff\xfe",
    json.dumps({"prompt": "x"}).encode(),
    json.dumps({"task": "has space", "prompt": "x"}).encode(),
    json.dumps({"task": "-leading", "prompt": "x"}).encode(),
    json.dumps({"task": "x" * 65, "prompt": "x"}).encode(),
    json.dumps({"task": "ok", "prompt": 5}).encode(),
    json.dumps({"task": "ok", "prompt": "\x1b\x07"}).encode(),
    json.dumps({"task": "ok", "prompt": "x" * (common.MAX_PROMPT_CHARS + 1)}).encode(),
    b" " * (common.MAX_BODY_BYTES + 1) + b"{}",
])
def test_parse_task_rejects_bad_bodies(raw):
    with pytest.raises(ValueError):
        common.parse_task(raw)


def clear_tasks():
    if common.TASKS.exists():
        for p in common.TASKS.iterdir():
            p.unlink()


def test_spool_keeps_order_and_drops_stale_or_broken():
    clear_tasks()
    now = time.time()
    common.spool_task({"task": "b", "prompt": "2"}, now=now - 10)
    common.spool_task({"task": "a", "prompt": "1"}, now=now - 20)
    common.spool_task({"task": "old", "prompt": "x"}, now=now - common.TASK_MAX_AGE_S - 1)
    (common.TASKS / f"{now:.6f}-junk.json").write_text("{not json")
    got = common.spooled_tasks(now=now)
    assert [t["task"] for _, t in got] == ["a", "b"]
    assert sorted(p.name.split("-", 1)[1] for p in common.TASKS.glob("*.json")) == ["a.json", "b.json"]


def test_task_body_is_marked_and_uses_dublin_time():
    t = {"task": "heartbeat", "prompt": "check things",
         "received_at": 1782891000}  # 2026-07-01 07:30 UTC = 08:30 in Dublin (IST)
    body = wake.task_body(t, 7)
    assert body.startswith("[Scheduled task heartbeat at 08:30, not a message from the owner] check things")
    assert "chat_id=7" in body
    assert "chat_id" not in wake.task_body(t, None)


def test_run_tasks_pastes_each_once_and_empties_the_queue(monkeypatch):
    clear_tasks()
    now = time.time()
    common.spool_task({"task": "one", "prompt": "first"}, now=now - 2)
    common.spool_task({"task": "two", "prompt": "second"}, now=now - 1)
    pasted = []
    monkeypatch.setattr(wake, "paste", pasted.append)
    monkeypatch.setattr(wake, "allowed_ids", lambda: {"7"})
    monkeypatch.setattr(wake, "DELIVERY_WAIT_S", 0)
    monkeypatch.setattr(wake.time, "sleep", lambda s: None)
    pruned = []
    monkeypatch.setattr(wake, "prune_schedule", pruned.append)
    # Claude saw the first one only; the second is logged as not seen, but not pasted again.
    monkeypatch.setattr(wake, "recent_transcript_lines",
                        lambda since: [line(now, wake.task_header({"task": "one", "received_at": now - 2}))])
    wake.run_tasks(now - 5)
    assert [b.split("]")[0] for b in pasted] == [
        f"[Scheduled task one at {wake.local_hhmm(now - 2)}, not a message from the owner",
        f"[Scheduled task two at {wake.local_hhmm(now - 1)}, not a message from the owner"]
    assert "first" in pasted[0] and "chat_id=7" in pasted[0]
    assert common.spooled_tasks() == []
    assert pruned == [["one", "two"]]  # both leave schedule.yaml, seen or not


def test_take_lock_waits_only_when_a_task_is_queued(monkeypatch, tmp_path):
    clear_tasks()
    import fcntl
    held = open(tmp_path / "lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    other = open(tmp_path / "lock", "w")
    monkeypatch.setattr(wake, "TASK_LOCK_WAIT_S", 0.5)
    t = time.time()
    assert wake.take_lock(other) is False and time.time() - t < 0.5  # plain wake: gives up at once
    common.spool_task({"task": "x", "prompt": "y"})
    monkeypatch.setattr(wake, "TASK_LOCK_WAIT_S", 10)
    threading.Timer(1, lambda: fcntl.flock(held, fcntl.LOCK_UN)).start()
    assert wake.take_lock(other) is True  # waited for the running wake to finish
    clear_tasks()


@pytest.fixture
def handler_server(monkeypatch):
    """The real wake handler on a local port, with the hold and wake.py stubbed out."""
    from http.server import ThreadingHTTPServer
    h = load_handler("s3cret")
    state = {"wakes": 0, "exhausted": False}
    monkeypatch.setattr(h, "run_wake", lambda: state.__setitem__("wakes", state["wakes"] + 1))
    monkeypatch.setattr(h, "hold", lambda m: not state["exhausted"])
    monkeypatch.setattr(h, "budget_exhausted", lambda: state["exhausted"])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), h.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    clear_tasks()
    yield f"http://127.0.0.1:{srv.server_port}/wake", state
    srv.shutdown()
    clear_tasks()


def post(url, body=None, secret="s3cret"):
    import urllib.error
    import urllib.request
    headers = {"X-Wake-Secret": secret} if secret else {}
    req = urllib.request.Request(url, data=body if body is not None else b"", headers=headers,
                                 method="POST")
    try:
        return urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


def test_handler_queues_a_valid_task(handler_server):
    url, state = handler_server
    assert post(url, task_json()) == 202
    assert [t["task"] for _, t in common.spooled_tasks()] == ["heartbeat"] and state["wakes"] == 1


def test_handler_plain_wake_still_works(handler_server):
    url, state = handler_server
    assert post(url) == 202
    assert common.spooled_tasks() == [] and state["wakes"] == 1


def test_handler_checks_the_secret_before_the_body(handler_server):
    url, state = handler_server
    assert post(url, task_json(), secret="wrong") == 403
    assert post(url, b"x" * (common.MAX_BODY_BYTES + 1), secret=None) == 403
    assert common.spooled_tasks() == [] and state["wakes"] == 0


def test_handler_rejects_bad_or_large_bodies(handler_server):
    url, state = handler_server
    assert post(url, b"{nope") == 400
    assert post(url, task_json(task="bad name")) == 400
    assert post(url, b"x" * (common.MAX_BODY_BYTES + 1)) == 413
    assert common.spooled_tasks() == [] and state["wakes"] == 0


def test_handler_drops_the_task_when_the_budget_is_used(handler_server):
    url, state = handler_server
    state["exhausted"] = True
    assert post(url, task_json()) == 429
    assert common.spooled_tasks() == []


# --- cold start that is not ready in time -------------------------------------------------------

def test_retry_ready_restarts_a_dead_session_and_waits_again(monkeypatch, tmp_path):
    monkeypatch.setattr(wake, "SCREENS", tmp_path / "screens")
    calls = []
    monkeypatch.setattr(wake, "tmux_alive", lambda: False)
    monkeypatch.setattr(wake, "hold", lambda m: calls.append(("hold", m)) or True)
    monkeypatch.setattr(wake, "wait_ready", lambda timeout: calls.append(("wait", timeout)) or True)
    real_sh = wake.sh
    monkeypatch.setattr(wake, "sh", lambda *a, **k: calls.append(("sh", a[0])) or real_sh("true"))
    assert wake.retry_ready() is True
    assert ("wait", wake.RETRY_READY_S) in calls
    assert any(c[0] == "sh" and c[1].endswith("start-agent.sh") for c in calls)
    assert len(list((tmp_path / "screens").glob("*-not-ready.txt"))) == 1


def test_retry_ready_gives_up_saves_screen_and_tells_the_owner(monkeypatch, tmp_path):
    clear_tasks()
    common.spool_task({"task": "garden-video", "prompt": "p"})
    monkeypatch.setattr(wake, "SCREENS", tmp_path / "screens")
    monkeypatch.setattr(wake, "tmux_alive", lambda: True)
    monkeypatch.setattr(wake, "hold", lambda m: True)
    monkeypatch.setattr(wake, "wait_ready", lambda timeout: False)
    monkeypatch.setattr(wake, "allowed_ids", lambda: {"7"})
    sent = []
    monkeypatch.setattr(wake, "send_message", lambda chat, text: sent.append((chat, text)))
    assert wake.retry_ready() is False
    assert sent and sent[0][0] == "7" and "garden-video" in sent[0][1]
    assert len(common.spooled_tasks()) == 1  # still queued for the next wake
    assert len(list((tmp_path / "screens").glob("*.txt"))) == 2
    clear_tasks()


def test_save_screen_keeps_only_the_newest(monkeypatch, tmp_path):
    monkeypatch.setattr(wake, "SCREENS", tmp_path)
    for i in range(wake.SCREENS_KEEP + 3):
        (tmp_path / f"2026010{i:02d}-old.txt").write_text("x")
    assert wake.save_screen("now") is not None
    assert len(list(tmp_path.glob("*.txt"))) == wake.SCREENS_KEEP
