#!/usr/bin/env python3
"""Tiny HTTP service on the Sprite's public URL (port 8080).

A request to the Sprite URL wakes the Sprite; if it carries the right secret we start wake.py.
Anything else gets a bare 403/404 and is counted: past a threshold the owner gets a Telegram
alert with the command that makes the URL private again.

When the daily awake budget is used up we answer 429 with {"resume_at": <epoch>} (next 00:00
UTC). The Worker remembers that and stops calling, because every request wakes the Sprite.

Scheduled wakes: the body may be {"task": <name>, "prompt": <text>}. It is read and
validated only after the secret check (400 if malformed, 413 if too large), queued in
~/.agent/tasks, and wake.py pastes it into the Claude session. An empty body is a plain wake.
"""
import hmac
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import (CONFIG, HERE, MAX_BODY_BYTES, STATE, allowed_ids, budget_exhausted, hold, log,
                    next_utc_midnight, note_unauthorised, parse_task, send_message, spool_task)

HOLD_MINUTES = 10  # same as wake.py; taken here so the Sprite stays up after we answer

SECRET = (CONFIG / "wake-secret").read_text().strip()


def secret_ok(given):
    """Constant-time check. Compares bytes: compare_digest raises on non-ASCII str."""
    return hmac.compare_digest(given.encode("utf-8", "replace"), SECRET.encode())


def send_alert(text):
    try:
        chat_id = next(iter(sorted(allowed_ids())), None)
        if chat_id:
            send_message(chat_id, text)
        log("handler: abuse alert sent")
    except Exception as e:
        log(f"handler: abuse alert failed: {type(e).__name__}")


def run_wake():
    """Start wake.py and reap it when it exits (no zombies)."""
    with open(STATE / "wake-stderr.log", "ab") as err:
        proc = subprocess.Popen([sys.executable, str(HERE / "wake.py")], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=err)
    threading.Thread(target=proc.wait, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # seconds; a client that stalls while sending a body is dropped

    def _reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _source(self):
        """Best guess at the caller's address (the Sprite proxy sits in front of us)."""
        fwd = self.headers.get("Fly-Client-IP") or self.headers.get("X-Forwarded-For", "")
        return (fwd.split(",")[0].strip() or self.client_address[0])[:64]

    def _reject(self, code):
        """Answer a request that failed auth, and count it (see note_unauthorised)."""
        alert = note_unauthorised(self._source())
        if alert:
            threading.Thread(target=send_alert, args=(alert,), daemon=True).start()
        self._reply(code)

    def do_POST(self):
        given = self.headers.get("X-Wake-Secret", "")
        if self.path != "/wake" or not secret_ok(given):
            return self._reject(403)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            return self._reply(400)
        if length > MAX_BODY_BYTES:
            log(f"handler: body of {length} bytes refused")
            return self._reply(413)
        try:
            task = parse_task(self.rfile.read(length) if length else b"")
        except (ValueError, OSError) as e:
            log(f"handler: bad wake body: {e}")
            return self._reply(400)
        # A request wakes the Sprite only for as long as it lasts. Take the hold before
        # answering, or the Sprite can freeze again before wake.py gets to run.
        if budget_exhausted() or not hold(HOLD_MINUTES):
            log("handler: wake refused, daily budget used"
                + (f"; task {task['task']} dropped" if task else ""))
            run_wake()  # sends the one-time "budget used up" notice
            body = json.dumps({"resume_at": next_utc_midnight()}).encode()
            return self._reply(429, body, "application/json")
        if task:
            spool_task(task)
            log(f"handler: wake accepted for task {task['task']}, hold taken")
        else:
            log("handler: wake accepted, hold taken")
        run_wake()
        self._reply(202, b"waking\n")

    def do_GET(self):
        self._reject(404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
