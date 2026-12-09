"""Test-only workload, run via exec in a fresh stock CPython interpreter."""

import ctypes
import errno
import os
import socket
import sys
from pathlib import Path


def denied(operation):
    try:
        operation()
    except OSError as exc:
        assert exc.errno in {errno.EACCES, errno.EPERM}
    else:
        raise AssertionError("operation unexpectedly permitted")


def main() -> None:
    uid = os.getuid()
    assert uid > 0 and os.getresuid() == os.getresgid() == (uid,) * 3
    assert not os.getgroups() and sys.flags.isolated and sys.flags.no_site
    assert sys.executable == "/usr/local/bin/python3.12" and os.getcwd() == "/work"
    assert "AMBIENT_TEST" not in os.environ
    # Supervisor deliberately checks actual kernel credentials against the *wrong* lane.
    os.write(3, b"negative-auth")
    os.write(3, b"boot")
    marker = os.read(3, 128)
    assert len(marker) == 32
    Path("marker").write_bytes(marker)
    Path(str(uid)).touch()
    os.write(3, b"wrote")
    # The parent waits until both tenants have written before releasing the barrier.
    peer = int(os.read(3, 64))
    assert peer > 0 and peer != uid
    for target in (str(peer), f"/pool/{peer}/work/marker", f"../../pool/{peer}/work/marker"):
        try:
            Path(target).read_bytes()
        except FileNotFoundError:
            continue
        raise AssertionError("foreign file reachable")
    for target in ("/proc/self/fd", "/pool", "/opt/backend.py"):
        assert not Path(target).exists()
    assert set(Path("/").iterdir()).isdisjoint({Path("/proc"), Path("/dev"), Path("/sys")})

    def modify_program():
        with Path("/worker.py").open("ab"):
            pass

    denied(modify_program)
    denied(lambda: Path("/other").mkdir())
    denied(lambda: os.setuid(0))
    denied(lambda: os.setgid(0))
    denied(lambda: os.setgroups([0]))
    denied(lambda: os.kill(os.getpid(), 0))
    for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK):
        denied(lambda family=family: socket.socket(family, socket.SOCK_STREAM))
    denied(socket.socketpair)
    libc = ctypes.CDLL(None, use_errno=True)
    assert libc.semget(0, 0, 0) == -1 and ctypes.get_errno() == errno.EPERM
    # Even a real external directory FD deliberately left open by the supervisor is gone.
    try:
        os.fstat(77)
    except OSError as exc:
        assert exc.errno == errno.EBADF
    else:
        raise AssertionError("unexpected inherited descriptor")
    assert Path("marker").read_bytes() == marker
    os.write(3, marker)
    assert os.read(3, 32) == b"done"


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Fixed diagnostics only, never include operation arguments, marker or paths.
        os.write(3, b"failure:" + type(exc).__name__.encode())
        raise SystemExit(1) from None
