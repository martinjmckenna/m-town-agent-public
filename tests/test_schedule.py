"""Tests for sprite/schedule.py (the schedule.yaml editor). Needs PyYAML:
uvx --with pyyaml --with tzdata pytest tests"""
import datetime as dt
import pathlib
import subprocess
import sys

import pytest

pytest.importorskip("yaml")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "sprite"))
import schedule as sc  # noqa: E402

NOW = dt.datetime(2026, 11, 25, 12, 0, tzinfo=sc.TZ)  # a Wednesday


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A clone of a bare 'GitHub' repo, plus a second clone standing in for the owner's phone."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(remote), str(work))
    for c in (work,):
        git(c, "config", "user.email", "t@example.com")
        git(c, "config", "user.name", "t")
    (work / "README.md").write_text("x\n")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "init")
    git(work, "push", "-q", "origin", "main")
    monkeypatch.setattr(sc, "REPO", work)
    monkeypatch.setattr(sc, "LOCK", tmp_path / "lock")
    return work, remote


def run(*argv, now=NOW):
    return sc.main(list(argv), now=now)


def remote_file(remote):
    return subprocess.run(["git", "--git-dir", str(remote), "show", "main:schedule.yaml"],
                          capture_output=True, text=True).stdout


def test_add_writes_valid_yaml_soonest_first_and_pushes(repo, capsys):
    work, remote = repo
    assert run("add", "heartbeat", "--daily", "08:30", "--prompt", "Daily heartbeat.") == 0
    assert run("add", "bins-check", "--at", "2026-11-26 18:00", "--prompt",
               "Is tomorrow bin day on the calendar?") == 0
    assert run("add", "brief", "--weekly", "Wed 13:00", "--prompt", "Line one.\nLine two.") == 0
    text = remote_file(remote)
    assert text.startswith("# Upcoming scheduled wakes")
    entries, errors = sc.parse(text)
    assert errors == []
    # soonest first: brief today 13:00, heartbeat tomorrow 08:30, bins-check tomorrow 18:00
    assert [e["name"] for e in entries] == ["brief", "heartbeat", "bins-check"]
    assert entries[0] == {"name": "brief", "weekly": "wed 13:00", "prompt": "Line one.\nLine two."}
    assert entries[2]["prompt"] == "Is tomorrow bin day on the calendar?"
    assert "Schedule bins-check: once at 2026-11-26 18:00" in git(work, "log", "-3", "--format=%s")


def test_add_refuses_bad_and_past_entries(repo, capsys):
    work, remote = repo
    assert run("add", "bad name", "--daily", "08:30", "--prompt", "p") == 2
    assert run("add", "x", "--daily", "8:30", "--prompt", "p") == 2
    assert run("add", "x", "--weekly", "fun 08:30", "--prompt", "p") == 2
    assert run("add", "x", "--at", "2026-11-25 12:01", "--prompt", "p") == 2  # too soon
    assert run("add", "x", "--at", "2026-02-30 12:00", "--prompt", "p") == 2
    assert run("add", "x", "--daily", "08:30", "--prompt", "  ") == 2
    assert run("add", "x", "--daily", "08:30", "--prompt", "p" * 2001) == 2
    assert remote_file(remote) == ""
    assert run("add", "x", "--daily", "08:30", "--prompt", "p") == 0
    assert run("add", "x", "--daily", "09:30", "--prompt", "p") == 2  # duplicate
    assert "already used" in capsys.readouterr().err


def test_remove(repo):
    work, remote = repo
    run("add", "x", "--daily", "08:30", "--prompt", "p")
    assert run("remove", "nope") == 2
    assert run("remove", "x") == 0
    assert sc.parse(remote_file(remote)) == ([], [])
    assert "(nothing scheduled)" in remote_file(remote)


def test_prune_drops_fired_and_stale_one_offs_only(repo):
    work, remote = repo
    run("add", "a", "--at", "2026-11-25 18:00", "--prompt", "p")
    run("add", "b", "--at", "2026-11-25 19:00", "--prompt", "p")
    run("add", "daily", "--daily", "08:30", "--prompt", "p")
    run("add", "c", "--at", "2026-11-26 09:00", "--prompt", "p")
    at = lambda h, m: dt.datetime(2026, 11, 25, h, m, tzinfo=sc.TZ)  # noqa: E731
    # 18:00 fired: a goes; b (19:00) is in the future even if named; daily never goes.
    assert run("prune", "--fired", "a", "b", "daily", now=at(18, 0)) == 0
    names = [e["name"] for e in sc.parse(remote_file(remote))[0]]
    assert names == ["b", "daily", "c"]
    # b never fired (Sprite down) and is now past the grace window: stale, dropped anyway.
    assert run("prune", now=at(19, 31)) == 0
    assert [e["name"] for e in sc.parse(remote_file(remote))[0]] == ["daily", "c"]
    assert "Prune past wakes: b" in git(work, "log", "-1", "--format=%s")
    commits = git(work, "rev-list", "--count", "HEAD")
    assert run("prune", now=at(19, 32)) == 0  # nothing to do: no commit
    assert git(work, "rev-list", "--count", "HEAD") == commits


def test_concurrent_edit_on_github_is_kept(repo, tmp_path):
    work, remote = repo
    run("add", "mine", "--daily", "08:30", "--prompt", "p")
    phone = tmp_path / "phone"
    git(tmp_path, "clone", "-q", str(remote), str(phone))
    git(phone, "config", "user.email", "m@example.com")
    git(phone, "config", "user.name", "m")
    f = phone / "schedule.yaml"
    f.write_text(f.read_text() + '\n- name: owners\n  daily: "07:00"\n  prompt: Hand edit.\n')
    git(phone, "commit", "-qam", "edit on phone")
    git(phone, "push", "-q")
    assert run("add", "later", "--daily", "10:00", "--prompt", "p") == 0
    names = {e["name"] for e in sc.parse(remote_file(remote))[0]}
    assert names == {"mine", "owners", "later"}


def test_a_broken_file_is_not_rewritten(repo, capsys):
    work, remote = repo
    (work / "schedule.yaml").write_text("- name: x\n  daily: 8:30\n  prompt: p\n")
    git(work, "add", ".")
    git(work, "commit", "-qm", "bad")
    git(work, "push", "-q")
    assert run("check") == 1
    assert run("add", "y", "--daily", "09:00", "--prompt", "p") == 2
    assert "fix them first" in capsys.readouterr().err
    assert "8:30" in remote_file(remote)


def test_parse_reads_unquoted_times_as_strings_and_hand_written_blocks():
    entries, errors = sc.parse("""
- name: x
  daily: 18:00
  prompt: |
    Two
    lines
- {name: y, weekly: "Mon, thu 18:00", prompt: p}
""")
    assert errors == []
    assert entries[0]["daily"] == "18:00" and entries[0]["prompt"] == "Two\nlines"
    assert sc.next_run(entries[1], NOW) == dt.datetime(2026, 11, 26, 18, 0, tzinfo=sc.TZ)


@pytest.mark.parametrize("prompt", [
    "plain text", "has: a colon", "# hash", "yes", "123", "- dash", "'quoted'", 'say "hi"',
    "trailing ", "multi\nline", "multi\n  indented", "ünïcode ☃", "a #b", "[x]", "{x}", "null",
])
def test_render_round_trips_any_prompt(prompt):
    e = {"name": "n", "daily": "08:30", "prompt": prompt}
    entries, errors = sc.parse(sc.render([e], NOW))
    assert errors == [] and entries == [{**e, "prompt": prompt.strip()}]  # parse trims, like add


def test_series_adds_numbered_one_offs_in_time_order_in_one_commit(repo, capsys):
    work, remote = repo
    before = int(git(work, "rev-list", "--count", "HEAD"))
    assert run("add", "stretch", "--at", "2026-11-27 09:00", "--at", "2026-11-26 09:00",
               "--at", "2026-11-28T09:00", "--prompt", "Send the owner this reminder: stretch.") == 0
    assert int(git(work, "rev-list", "--count", "HEAD")) == before + 1
    entries = sc.parse(remote_file(remote))[0]
    assert [(e["name"], e["at"]) for e in entries] == [
        ("stretch-1", "2026-11-26 09:00"), ("stretch-2", "2026-11-27 09:00"),
        ("stretch-3", "2026-11-28 09:00")]
    assert "3 one-offs" in git(work, "log", "-1", "--format=%s")
    assert "stretch-3: Sat 28 Nov 09:00" in capsys.readouterr().out


def test_series_is_checked_as_a_whole(repo):
    work, remote = repo
    ok = ["--at", "2026-11-26 09:00"]
    assert run("add", "s", *ok, "--at", "2026-11-25 12:01", "--prompt", "p") == 2  # one too soon
    assert run("add", "s", *ok, *ok, "--prompt", "p") == 2  # same time twice
    assert run("add", "s", *ok, "--at", "tomorrow", "--prompt", "p") == 2
    many = [a for d in range(1, 22) for a in ("--at", f"2026-12-{d:02d} 09:00")]
    assert run("add", "s", *many, "--prompt", "p") == 2  # over MAX_SERIES
    assert run("add", "x" * 63, *ok, "--at", "2026-11-27 09:00", "--prompt", "p") == 2  # name-1 too long
    assert remote_file(remote) == ""  # nothing written


def test_series_names_cannot_clash(repo, capsys):
    work, remote = repo
    run("add", "stretch", "--at", "2026-11-26 09:00", "--at", "2026-11-27 09:00", "--prompt", "p")
    assert run("add", "stretch", "--daily", "08:00", "--prompt", "p") == 2  # base name taken by series
    assert run("add", "stretch-1", "--daily", "08:00", "--prompt", "p") == 2
    run("add", "walk", "--daily", "08:00", "--prompt", "p")
    assert run("add", "walk", "--at", "2026-11-26 09:00", "--at", "2026-11-27 09:00", "--prompt", "p") == 2
    assert "already used" in capsys.readouterr().err


def test_remove_a_whole_series_or_one_member(repo):
    work, remote = repo
    run("add", "s", "--at", "2026-11-26 09:00", "--at", "2026-11-27 09:00", "--at", "2026-11-28 09:00",
        "--prompt", "p")
    run("add", "other", "--daily", "08:00", "--prompt", "p")
    assert run("remove", "s-2") == 0
    assert [e["name"] for e in sc.parse(remote_file(remote))[0]] == ["other", "s-1", "s-3"]
    assert run("remove", "s") == 0
    assert [e["name"] for e in sc.parse(remote_file(remote))[0]] == ["other"]
    assert "Unschedule s-1, s-3" in git(work, "log", "-1", "--format=%s")


def test_series_members_prune_one_at_a_time(repo):
    work, remote = repo
    run("add", "s", "--at", "2026-11-26 09:00", "--at", "2026-11-27 09:00", "--prompt", "p")
    assert run("prune", "--fired", "s-1", now=dt.datetime(2026, 11, 26, 9, 0, tzinfo=sc.TZ)) == 0
    assert [e["name"] for e in sc.parse(remote_file(remote))[0]] == ["s-2"]
