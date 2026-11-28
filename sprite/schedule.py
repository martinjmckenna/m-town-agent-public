#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6", "tzdata"]
# ///
"""Edit the agent's schedule of timed wakes: schedule.yaml in the agent-home repo.

The Cloudflare Worker reads that file every minute and wakes the Sprite with an entry's prompt at
its time (Europe/Dublin). This script is how the agent changes it: it validates the entry, then
commits and pushes, so a malformed file never reaches the Worker. The owner can read the file on
GitHub (and edit it there too).

    schedule.py list
    schedule.py add NAME (--at "YYYY-MM-DD HH:MM" | --daily HH:MM | --weekly "mon,thu HH:MM")
                    --prompt TEXT            (--prompt - reads the prompt from stdin)
    schedule.py add NAME --at T1 --at T2 ... --prompt TEXT
                                             (a series: one-offs NAME-1, NAME-2, ... in time order)
    schedule.py remove NAME                  (an entry, or every entry of the series NAME)
    schedule.py prune [--fired NAME ...]     (wake.py runs this after pasting a task)
    schedule.py check                        (validate the file; exit 1 if it has errors)

prune drops one-off entries that have fired (the names given) and any one-off more than
GRACE_MINUTES past (the Worker no longer fires those). Recurring entries are never pruned.

Keep the format and the checks in step with worker/src/schedule.ts.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

import yaml

TZ = ZoneInfo("Europe/Dublin")
HOME = pathlib.Path.home()
REPO = pathlib.Path(os.environ.get("SCHEDULE_REPO", HOME / "agent-home"))
FILE = "schedule.yaml"
LOCK = pathlib.Path(os.environ.get("SCHEDULE_LOCK", HOME / ".agent" / "schedule.lock"))
GRACE_MINUTES = 30  # worker/src/schedule.ts GRACE_MINUTES
MIN_LEAD_MINUTES = 2  # a one-off must be at least this far ahead, or the Worker may miss it
MAX_SERIES = 20  # one-offs a single add may create
MAX_PROMPT = 2000  # worker MAX_PROMPT, and the Sprite's wake handler limit

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
AT_RE = re.compile(r"\d{4}-\d{2}-\d{2} ([01]\d|2[0-3]):[0-5]\d")
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
KEYS = {"name", "prompt", "at", "daily", "weekly"}

HEADER = """\
# Upcoming scheduled wakes for the agent, soonest first. Times are Europe/Dublin.
# At each time the Cloudflare Worker wakes the Sprite and the agent runs the prompt.
# One-off entries (at:) are removed once they have run; daily/weekly ones stay until removed.
# The agent edits this file with ~/agent/schedule.py, which rewrites it: comments other than
# this header are not kept. Hand edits are fine; keep to the same shape:
#
#   - name: unique-name            letters, digits, _ . - (no spaces)
#     at: "2026-11-26 18:00"       or  daily: "08:30"  or  weekly: "mon,thu 18:00"
#     prompt: What to do.
"""


class ScheduleError(Exception):
    pass


# --- reading and checking ---------------------------------------------------------------------

def parse(text):
    """(entries, errors). Each entry is a dict with name, prompt and one of at/daily/weekly, all
    strings. Bad entries are reported and left out, as the Worker does."""
    try:
        doc = yaml.load(text, Loader=yaml.BaseLoader)  # every scalar a string, like the failsafe schema
    except yaml.YAMLError as e:
        return [], [f"not valid YAML: {str(e).splitlines()[0]}"]
    if doc in (None, "", []):
        return [], []
    if not isinstance(doc, list):
        return [], ["the file must be a list of entries"]
    entries, errors, seen = [], [], set()
    for i, raw in enumerate(doc, 1):
        if not isinstance(raw, dict):
            errors.append(f"entry {i}: not a mapping")
            continue
        e = {k: v.strip() if isinstance(v, str) else v for k, v in raw.items()}
        err = entry_error(e) or ("duplicate name" if e.get("name") in seen else None)
        if err:
            errors.append(f"entry {i} ({e.get('name', '')}): {err}")
            continue
        seen.add(e["name"])
        entries.append(e)
    return entries, errors


def entry_error(e):
    unknown = set(e) - KEYS
    if unknown:
        return f"unknown key {', '.join(sorted(unknown))}"
    if not all(isinstance(v, str) for v in e.values()):
        return "every value must be plain text"
    if not NAME_RE.fullmatch(e.get("name", "")):
        return "bad name (letters, digits, _ . -; up to 64; no spaces)"
    if not e.get("prompt") or len(e["prompt"]) > MAX_PROMPT:
        return f"prompt empty or over {MAX_PROMPT} characters"
    when = [k for k in ("at", "daily", "weekly") if k in e]
    if len(when) != 1:
        return "needs exactly one of at, daily, weekly"
    v = e[when[0]]
    if when[0] == "at":
        if not AT_RE.fullmatch(v):
            return 'bad at (want "YYYY-MM-DD HH:MM")'
        try:
            dt.datetime.strptime(v, "%Y-%m-%d %H:%M")
        except ValueError:
            return "bad at (no such date)"
    elif when[0] == "daily":
        if not TIME_RE.fullmatch(v):
            return 'bad daily (want "HH:MM")'
    else:
        days, _, t = v.rpartition(" ")
        ds = [d.strip().lower() for d in days.split(",") if d.strip()]
        if not ds or any(d not in DAYS for d in ds) or not TIME_RE.fullmatch(t):
            return 'bad weekly (want "mon,thu HH:MM")'
    return None


def next_run(e, now):
    """Next local datetime the entry fires at or after `now` (minute resolution), or for a past
    one-off its own time."""
    if "at" in e:
        return dt.datetime.strptime(e["at"], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    if "daily" in e:
        days, t = DAYS, e["daily"]
    else:
        d, _, t = e["weekly"].rpartition(" ")
        days = [x.strip().lower() for x in d.split(",")]
    h, m = map(int, t.split(":"))
    base = now.astimezone(TZ).replace(second=0, microsecond=0)
    for k in range(8):
        day = base + dt.timedelta(days=k)
        cand = day.replace(hour=h, minute=m)
        if DAYS[cand.weekday()] in days and cand >= base:
            return cand
    raise AssertionError("unreachable")


def describe(e):
    if "at" in e:
        return f"once at {e['at']}"
    if "daily" in e:
        return f"daily at {e['daily']}"
    d, _, t = e["weekly"].rpartition(" ")
    return f"weekly on {d} at {t}"


# --- writing ----------------------------------------------------------------------------------

def _scalar(s, indent):
    """A YAML scalar that reads well on a phone: plain if safe, a block for multi-line text, else
    double-quoted (JSON strings are valid YAML)."""
    if "\n" in s:
        lines = s.split("\n")
        if all(not ln[:1].isspace() for ln in lines if ln):
            pad = " " * (indent + 2)
            return "|-\n" + "\n".join(pad + ln if ln else "" for ln in lines)
        return json.dumps(s, ensure_ascii=False)
    plain_ok = (re.fullmatch(r"[A-Za-z][^#:\n]*", s) is not None and not s.endswith(" ")
                and yaml.load(s, Loader=yaml.SafeLoader) == s)
    return s if plain_ok else json.dumps(s, ensure_ascii=False)


def render(entries, now):
    entries = sorted(entries, key=lambda e: next_run(e, now))
    out = [HEADER]
    if not entries:
        out.append("# (nothing scheduled)\n")
    for e in entries:
        out.append(f"\n- name: {e['name']}\n")
        for k in ("at", "daily", "weekly"):
            if k in e:
                out.append(f"  {k}: {json.dumps(e[k])}\n")
        out.append(f"  prompt: {_scalar(e['prompt'], 2)}\n")
    return "".join(out)


# --- git --------------------------------------------------------------------------------------

def git(*args, check=True):
    r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, timeout=60)
    if check and r.returncode != 0:
        raise ScheduleError(f"git {' '.join(args[:2])} failed: {(r.stderr or r.stdout).strip()[-400:]}")
    return r


def pull():
    git("pull", "--rebase", "--autostash", "-q")


def commit_and_push(message):
    git("add", FILE)
    if git("diff", "--cached", "--quiet", "--", FILE, check=False).returncode == 0:
        return False  # nothing changed
    git("commit", "-q", "-m", message, "--", FILE)
    if git("push", "-q", check=False).returncode != 0:
        pull()  # someone (the owner on GitHub) pushed meanwhile
        git("push", "-q")
    return True


@contextlib.contextmanager
def locked():
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load():
    p = REPO / FILE
    return parse(p.read_text()) if p.exists() else ([], [])


def change(mutate, message, now):
    """Pull, apply `mutate(entries) -> entries`, write, commit and push. Refuses to rewrite a file
    with errors in it (that would silently drop the bad entries)."""
    with locked():
        pull()
        entries, errors = load()
        if errors:
            raise ScheduleError("schedule.yaml has errors; fix them first:\n  " + "\n  ".join(errors))
        new = mutate(list(entries))
        if new is None:
            return False
        (REPO / FILE).write_text(render(new, now))
        return commit_and_push(message() if callable(message) else message)


# --- commands ---------------------------------------------------------------------------------

def cmd_list(args, now):
    with contextlib.suppress(ScheduleError):
        pull()  # show the owner's own edits too; work from the local copy if offline
    entries, errors = load()
    for err in errors:
        print(f"ERROR {err}")
    if not entries:
        print("nothing scheduled")
    for e in sorted(entries, key=lambda e: next_run(e, now)):
        nxt = next_run(e, now)
        past = " (past, not yet pruned)" if "at" in e and nxt < now else ""
        print(f"{e['name']}: {describe(e)}; next {nxt:%a %d %b %H:%M}{past}\n    {e['prompt']}")
    return 1 if errors else 0


def series_members(name, entries):
    """Entries named NAME-<n>: the one-offs a series add created."""
    pat = re.compile(re.escape(name) + r"-\d+")
    return [x for x in entries if pat.fullmatch(x["name"])]


def build_entries(args, prompt):
    """The entries one add creates: a single entry, or a series of one-offs NAME-1.. in time order."""
    if args.daily:
        return [{"name": args.name, "prompt": prompt, "daily": args.daily}]
    if args.weekly:
        return [{"name": args.name, "prompt": prompt, "weekly": args.weekly.lower()}]
    ats = [a.replace("T", " ") for a in args.at]
    if len(ats) == 1:
        return [{"name": args.name, "prompt": prompt, "at": ats[0]}]
    if len(ats) > MAX_SERIES:
        raise ScheduleError(f"a series can have at most {MAX_SERIES} times")
    if len(set(ats)) != len(ats):
        raise ScheduleError("the same time is given twice")
    if any(not AT_RE.fullmatch(a) for a in ats):  # sort only well-formed times; checked below too
        raise ScheduleError('bad at (want "YYYY-MM-DD HH:MM")')
    ats.sort()
    return [{"name": f"{args.name}-{i}", "prompt": prompt, "at": a} for i, a in enumerate(ats, 1)]


def cmd_add(args, now):
    prompt = (sys.stdin.read() if args.prompt == "-" else args.prompt).strip()
    new = build_entries(args, prompt)
    for e in new:
        if err := entry_error(e):
            raise ScheduleError(f"{e['name']}: {err}")
        if "at" in e and next_run(e, now) < now + dt.timedelta(minutes=MIN_LEAD_MINUTES):
            raise ScheduleError(f"{e['at']} is not at least {MIN_LEAD_MINUTES} min in the future "
                                f"(now {now.astimezone(TZ):%Y-%m-%d %H:%M} Europe/Dublin)")

    def mutate(entries):
        names = {x["name"] for x in entries}
        clash = [e["name"] for e in new if e["name"] in names]
        if args.name in names or series_members(args.name, entries):
            clash.append(args.name)
        if clash:
            taken = sorted(set(clash) - {args.name}) or sorted(set(clash))
            by = "" if taken == [args.name] else f" (by {', '.join(taken)})"
            raise ScheduleError(f"the name {args.name} is already used{by}; pick another name "
                                f"or remove it first")
        return entries + new

    if len(new) == 1:
        e = new[0]
        change(mutate, f"Schedule {e['name']}: {describe(e)}", now)
        print(f"scheduled {e['name']}: {describe(e)}; next {next_run(e, now):%a %d %b %H:%M} Europe/Dublin")
    else:
        change(mutate, f"Schedule {args.name}: {len(new)} one-offs, {new[0]['at']} to {new[-1]['at']}", now)
        print(f"scheduled {len(new)} one-offs (Europe/Dublin):")
        for e in new:
            print(f"  {e['name']}: {next_run(e, now):%a %d %b %H:%M}")
    return 0


def cmd_remove(args, now):
    gone = []

    def mutate(entries):
        exact = [x for x in entries if x["name"] == args.name]
        drop = exact or series_members(args.name, entries)  # a series by its base name
        if not drop:
            raise ScheduleError(f"no entry or series named {args.name}")
        gone.extend(x["name"] for x in drop)
        return [x for x in entries if x not in drop]

    change(mutate, lambda: f"Unschedule {', '.join(gone)}", now)
    print(f"removed {', '.join(gone)}")
    return 0


def prune_entries(entries, fired, now):
    """Entries left after dropping fired one-offs (at or before now) and stale ones."""
    stale = now - dt.timedelta(minutes=GRACE_MINUTES)
    keep = []
    for e in entries:
        if "at" in e:
            t = next_run(e, now)
            if t < stale or (e["name"] in fired and t <= now):
                continue
        keep.append(e)
    return keep


def cmd_prune(args, now):
    gone = []

    def mutate(entries):
        keep = prune_entries(entries, set(args.fired), now)
        gone.extend(x["name"] for x in entries if x not in keep)
        return keep if gone else None

    change(mutate, lambda: "Prune past wakes: " + ", ".join(gone), now)
    print("pruned " + ", ".join(gone) if gone else "nothing to prune")
    return 0


def cmd_check(args, now):
    entries, errors = load()
    for err in errors:
        print(f"ERROR {err}")
    print(f"{len(entries)} valid entr{'y' if len(entries) == 1 else 'ies'}")
    return 1 if errors else 0


def main(argv=None, now=None):
    now = now or dt.datetime.now(TZ)
    ap = argparse.ArgumentParser(prog="schedule.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("check")
    a = sub.add_parser("add")
    a.add_argument("name")
    w = a.add_mutually_exclusive_group(required=True)
    w.add_argument("--at", action="append",
                   help='one-off, "YYYY-MM-DD HH:MM" Europe/Dublin; repeat it for a series')
    w.add_argument("--daily", help='"HH:MM"')
    w.add_argument("--weekly", help='"mon,thu HH:MM"')
    a.add_argument("--prompt", required=True, help="what the agent should do; - reads stdin")
    r = sub.add_parser("remove")
    r.add_argument("name")
    p = sub.add_parser("prune")
    p.add_argument("--fired", nargs="*", default=[])
    args = ap.parse_args(argv)
    try:
        return {"list": cmd_list, "add": cmd_add, "remove": cmd_remove, "prune": cmd_prune,
                "check": cmd_check}[args.cmd](args, now)
    except ScheduleError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
