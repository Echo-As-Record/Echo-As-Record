"""Disposable two-lane proof. No requests, deployment credentials, paths or commands."""

import os
import secrets
import signal
import sys
from pathlib import Path

sys.path.insert(0, "/opt")
from backend import CAPS, POOL, allocate, authenticated_read, check_supervisor, spawn


def check_status(pid, uid):
    fields = dict(
        line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
    )
    assert all(list(map(int, fields[k].split())) == [uid] * 4 for k in ("Uid", "Gid"))
    assert not fields["Groups"].strip()
    assert all(int(fields[k], 16) == 0 for k in ("CapInh", "CapPrm", "CapEff", "CapAmb"))
    assert int(fields["CapBnd"], 16) == CAPS
    assert int(fields["NoNewPrivs"]) == 1 and int(fields["Seccomp"]) == 2
    assert int(fields["Seccomp_filters"]) > int(
        next(
            x.split(":")[1]
            for x in Path("/proc/self/status").read_text().splitlines()
            if x.startswith("Seccomp_filters:")
        )
    )


def deadline(*_):
    raise TimeoutError("disposable isolation proof exceeded deadline")


def main():
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(40)
    check_supervisor()
    assert not any(POOL.iterdir())
    os.environ["AMBIENT_TEST"] = "not-for-the-child"
    fd = os.open("/", os.O_DIRECTORY | os.O_RDONLY)
    os.dup2(fd, 77, inheritable=True)
    os.close(fd)
    a, b = allocate(), allocate()
    assert a != b
    markers = {uid: secrets.token_bytes(32) for uid in (a, b)}
    active = {uid: spawn(uid) for uid in (a, b)}
    for uid, (pid, channel) in active.items():
        channel.settimeout(8)
        try:
            authenticated_read(channel, pid, b if uid == a else a)
        except PermissionError as exc:
            assert str(exc) == "wrong lane identity", child_status(pid)
        else:
            raise AssertionError("accepted foreign identity")
        assert authenticated_read(channel, pid, uid) == b"boot"
        check_status(pid, uid)
        channel.sendall(markers[uid])
    for uid, (pid, channel) in active.items():
        assert authenticated_read(channel, pid, uid) == b"wrote"
    for uid, (_, channel) in active.items():
        channel.sendall(str(b if uid == a else a).encode())
    for uid, (pid, channel) in active.items():
        result = authenticated_read(channel, pid, uid)
        if result != markers[uid]:
            raise AssertionError("tenant invariant failed")
        check_status(pid, uid)
        channel.sendall(b"done")
        channel.close()
        assert os.waitpid(pid, 0) == (pid, 0)
    print(
        "PASS: two stock CPython tenants; peer auth denied; isolated files; network/IPC denied; "
        "caps empty; no_new_privs; additive seccomp"
    )


def child_status(pid):
    return os.waitpid(pid, os.WNOHANG)[1]


if __name__ == "__main__":
    if sys.argv[1:] == ["--service"]:
        from prove_service import exercise

        signal.signal(signal.SIGALRM, deadline)
        signal.alarm(50)
        exercise(check_status)
    else:
        assert len(sys.argv) == 1
        main()
