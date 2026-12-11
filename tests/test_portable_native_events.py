"""Native lifecycle log security, retention, independent writers and readers."""

import fcntl
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from deploy.portable.native import events


@pytest.fixture
def directory(tmp_path):
    folder = tmp_path / "logs"
    folder.mkdir(mode=0o700)
    return folder


def logger(directory, keep=3):
    log = events.EventLog(directory, 1, keep, "info")
    log.limit = 48  # one short entry per file
    return log


def test_empty_and_filtered_logs(directory, capsys):
    events.show(directory, 10, False)
    log = events.EventLog(directory, 1, 2, "warning")
    log.write("quiet")
    assert not list(directory.iterdir())
    log.write("注意", "warning")
    log.write("failure", "error")
    events.show(directory, 0, False)
    assert capsys.readouterr().out == ""
    events.show(directory, 10, False)
    assert [s.split(" ", 1)[1] for s in capsys.readouterr().out.splitlines()] == [
        "WARNING 注意",
        "ERROR failure",
    ]
    with pytest.raises(ValueError):
        log.write("bad", "invalid")
    with pytest.raises(ValueError):
        events.show(directory, -1, False)
    for values in [(0, 1, "info"), (1, False, "info"), (1, 1, "verbose")]:
        with pytest.raises(ValueError):
            events.EventLog(directory, *values)


@pytest.mark.parametrize("message", ["", "forged\nline", "\x1b[2J", "\r", "🙂" * 1025])
def test_reject_injection_and_overlong_events(directory, message):
    with pytest.raises(ValueError):
        logger(directory).write(message)
    assert not list(directory.iterdir())


def test_rotation_retention_and_cross_file_tail(directory, capsys):
    log = logger(directory)
    for i in range(7):
        log.write(f"event-{i}")
    assert sorted(p.name for p in directory.iterdir()) == [
        "events.log",
        "events.log.1",
        "events.log.2",
    ]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in directory.iterdir())
    events.show(directory, 2, False)
    assert [s.split()[-1] for s in capsys.readouterr().out.splitlines()] == ["event-5", "event-6"]
    logger(directory, keep=1).write("replace")
    assert list(directory.iterdir()) == [directory / "events.log"]
    events.show(directory, 50, False)
    assert capsys.readouterr().out.endswith(" INFO replace\n")


@pytest.mark.parametrize("name", ["events.log", "events.log.1"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "mode", "directory"])
def test_unsafe_active_or_archive_refused_before_rotation(directory, name, kind, capsys):
    target = directory.parent / "target"
    target.write_bytes(b"not log data\n")
    target.chmod(0o600)
    if name != "events.log":
        logger(directory).write("first")
    entry = directory / name
    if kind == "symlink":
        entry.symlink_to(target)
    elif kind == "hardlink":
        entry.hardlink_to(target)
    elif kind == "fifo":
        os.mkfifo(entry, 0o600)
    elif kind == "directory":
        entry.mkdir(mode=0o700)
    else:
        entry.touch()
        entry.chmod(0o640)
    baseline = {p.name: p.lstat() for p in directory.iterdir()}
    with pytest.raises(ValueError, match="unsafe"):
        logger(directory).write("second")
    with pytest.raises(ValueError, match="unsafe"):
        events.show(directory, 10, False)
    assert capsys.readouterr().out == ""
    # Reading target can update the hard-linked entry's atime; compare stats first.
    assert baseline == {p.name: p.lstat() for p in directory.iterdir()}
    assert target.read_bytes() == b"not log data\n"


def test_unsafe_directory_and_mount_alias(directory, monkeypatch):
    alias = directory.parent / "alias"
    alias.symlink_to(directory)
    with pytest.raises((OSError, ValueError)):
        logger(alias).write("no")
    directory.chmod(0o750)
    with pytest.raises(ValueError):
        logger(directory).write("no")
    directory.chmod(0o700)
    logger(directory).write("one")
    monkeypatch.setattr(events, "_mount", lambda fd: fd)
    with pytest.raises(ValueError, match="identity"):
        logger(directory).write("two")
    with pytest.raises(ValueError, match="identity"):
        events.show(directory, 1, False)


@pytest.mark.parametrize("data", [b"partial", b"\x1b[2J\n", b"x" * 9000 + b"\n", b"\xff\n"])
def test_damaged_log_never_prints_raw_line(directory, capsys, data):
    path = directory / "events.log"
    path.touch(mode=0o600)
    path.write_bytes(data)
    with pytest.raises(ValueError):
        events.show(directory, 1, False)
    assert capsys.readouterr().out == ""


def test_short_append_does_not_damage_previous_or_next_event(directory, monkeypatch, capsys):
    log = events.EventLog(directory, 1, 2, "info")
    log.write("first")
    write = os.write
    with monkeypatch.context() as patch:
        patch.setattr(os, "write", lambda fd, line: write(fd, line[:4]))
        with pytest.raises(OSError, match="short event"):
            log.write("incomplete")
    log.write("last")
    events.show(directory, 2, False)
    assert [s.split()[-1] for s in capsys.readouterr().out.splitlines()] == ["first", "last"]


def test_contention_times_out_without_writing(directory, monkeypatch):
    monkeypatch.setattr(events, "_LOCK_TIMEOUT", 0)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(TimeoutError):
            logger(directory).write("no")
        assert not list(directory.iterdir())
    finally:
        os.close(fd)
    logger(directory).write("available")


def test_follow_picks_up_pre_rotation_bytes_and_new_files(directory, monkeypatch, capsys):
    log = events.EventLog(directory, 1, 3, "info")
    log.write("before")
    log.write("tail")
    ticks = iter(range(2))

    def next_tick(_):
        if next(ticks) == 0:
            log.write("appended")
            logger(directory).write("rotated")
            logger(directory).write("restarted")
        else:
            logger(directory, keep=1).write("retained")

    monkeypatch.setattr(events.time, "sleep", next_tick)
    with pytest.raises(StopIteration):
        events.show(directory, 1, True)
    assert [s.split()[-1] for s in capsys.readouterr().out.splitlines()] == [
        "tail",
        "appended",
        "rotated",
        "restarted",
        "retained",
    ]


def test_independent_process_writers_rotate_without_duplicates(directory, capsys):
    code = """
from events import EventLog
from pathlib import Path
import sys
log = EventLog(Path(sys.argv[1]), 1, 3, 'info')
for i in range(100):
    log.write('x' * 4000 + ' ' + sys.argv[2] + ':' + str(i))
"""
    native = Path(__file__).resolve().parents[1] / "deploy/portable/native"
    children = [
        subprocess.Popen([sys.executable, "-B", "-c", code, str(directory), str(n)], cwd=native)
        for n in range(3)
    ]
    try:
        for child in children:
            assert child.wait(30) == 0
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
    assert (directory / "events.log.1").is_file()
    assert all(p.stat().st_size <= 1024 * 1024 for p in directory.iterdir())
    events.show(directory, 300, False)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 300
    assert {s.split()[-1] for s in lines} == {f"{n}:{i}" for n in range(3) for i in range(100)}
    events.show(directory, 87, False)
    assert capsys.readouterr().out.splitlines() == lines[-87:]
