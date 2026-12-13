"""Unprivileged checks for the restricted supervisor, using only synthetic local streams."""

import asyncio
import ctypes
import importlib
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[1] / "deploy/portable/compose-isolation"
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or os.uname().machine not in ("x86_64", "aarch64"),
    reason="Linux native worker",
)


@pytest.fixture
def daemon(monkeypatch):
    monkeypatch.setattr(sys, "path", [str(HERE), *sys.path])
    for name in ("daemon", "ledger", "backend"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    try:
        yield importlib.import_module("daemon")
    finally:
        for name in ("daemon", "ledger", "backend"):
            sys.modules.pop(name, None)


def test_explicit_only_and_dual_abi(daemon, monkeypatch, tmp_path):
    b = daemon.backend
    assert not b.RESTRICTED and {"connect", "bind"} <= set(b._allowed(True))
    assert b._service_argv(None)[0] == "/usr/local/bin/python3.12"
    with pytest.raises(ValueError):
        b.configure_restricted(Path("relative"), tmp_path)
    assert not b.RESTRICTED
    monkeypatch.setattr(b, "RESTRICTED", True)
    with pytest.raises(ValueError):
        b._allowed(False)
    assert b._service_argv(None)[0] == "/python/bin/python3.12"
    resolve = b._libseccomp().seccomp_syscall_resolve_name_arch
    resolve.argtypes = [ctypes.c_uint32, ctypes.c_char_p]
    for machine, arch in [("aarch64", 0xC00000B7), ("x86_64", 0xC000003E)]:
        monkeypatch.setattr(os, "uname", lambda machine=machine: SimpleNamespace(machine=machine))
        allowed = b._allowed(True)
        assert not {
            "connect",
            "bind",
            "sendto",
            "sendmsg",
            "recvmsg",
            "kill",
            "tgkill",
            "ptrace",
            "unshare",
        } & set(allowed)
        assert all(resolve(arch, call.encode()) >= 0 for call in allowed)
    monkeypatch.setattr(b, "check_supervisor", lambda: None)
    for bad in (19999, 400000, 2**32):
        with pytest.raises(ValueError):
            b._root(bad)


@pytest.mark.parametrize(
    "tag,pid_offset", [(b"m", 0), (b"p", 1), (b"storage", 0), (b"\0outside", 0)]
)
def test_reject_missing_grant_wrong_pid_and_unknown_tags(daemon, tag, pid_offset):
    async def probe():
        host, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        lease, peer = socket.socketpair()
        with host, child, lease, peer:
            host.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            service = daemon.Lease(os.getuid(), lease)
            service.pid = os.getpid() + pid_offset
            child.send(tag)
            with pytest.raises(PermissionError):
                await asyncio.wait_for(service._restricted(host, False), 2)
            for end in (child, peer):
                end.setblocking(False)
                with pytest.raises(BlockingIOError):
                    end.recv(1)

    asyncio.run(probe())


# Exercise both the CPython socket extension and psycopg's actual bundled libpq.
# No real database, no live account, no filesystem privileges or external traffic.
_PROBE = r"""
import asyncio, ctypes, errno, os, socket, sys, threading
import psycopg
libc = ctypes.CDLL('libc.so.6', use_errno=True)
for fn in (libc.bind,libc.connect,libc.sendmsg,libc.recvmsg):
    assert fn(-1,None,0)==-1 and ctypes.get_errno()==errno.EPERM
for op in (lambda:os.kill(os.getpid(),0), lambda:socket.socket(socket.AF_INET),
           lambda:socket.socket(socket.AF_UNIX).bind(b'\0synthetic'),
           lambda:socket.socket(socket.AF_UNIX).connect(b'\0synthetic'),
           lambda:socket.socket(socket.AF_UNIX).connect('/state/control.sock')):
    try: op()
    except PermissionError: pass
    else: raise AssertionError('unrestricted operation')
with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(2)
    s.connect('/state/storage.sock')
    assert not os.get_blocking(s.fileno()) and not os.get_inheritable(s.fileno())
    assert s.recv(1)==b's'
async def broker():
    reader,writer=await asyncio.open_unix_connection('/grants/broker.sock')
    assert await reader.readexactly(1)==b'b'
    writer.close()
    await writer.wait_closed()
asyncio.run(broker())
results=[]
def model():
    with socket.socket(socket.AF_UNIX) as s:
        s.connect('/grants/model.sock')
        results.append(s.recv(1))
threads=[threading.Thread(target=model) for _ in range(4)]
for t in threads:t.start()
for t in threads:t.join()
assert results==[b'm']*4
try:
    psycopg.connect(host='/grants',port=5432,user='synthetic',dbname='synthetic',sslmode='disable',connect_timeout=2)
except psycopg.OperationalError: pass
else: raise AssertionError('unexpected PostgreSQL')
"""

_LAUNCH = """
import os, sys
sys.path.insert(0,sys.argv[1])
import backend
backend.RESTRICTED=True
os.dup2(int(sys.argv[2]),3)
os.set_inheritable(3,True)
if int(sys.argv[2])!=3:os.close(int(sys.argv[2]))
backend._filter(backend._libseccomp(),service=True)
os.execve(sys.executable,[sys.executable,'-IB','-c',sys.argv[4]],{'LD_PRELOAD':sys.argv[3],'LANG':'C.UTF-8'})
"""


def test_real_restricted_connections(daemon, tmp_path, monkeypatch):
    shared = tmp_path / "lane-connect.so"
    subprocess.run(
        [
            "gcc",
            "-std=c11",
            "-O2",
            "-fPIC",
            "-shared",
            "-pthread",
            "-Wall",
            "-Werror",
            "-Wl,-z,relro,-z,now",
            "-o",
            shared,
            HERE / "lane-connect.c",
        ],
        check=True,
    )

    async def probe():
        host, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        lease, peer = socket.socketpair()
        with host, child, lease, peer:
            host.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            service = daemon.Lease(os.getuid(), lease)

            def storage(uid, pid, name, timeout):
                assert (uid, pid, name) == (os.getuid(), service.pid, "storage.sock")
                server, client = socket.socketpair()
                with server:
                    server.sendall(b"s")
                return client

            monkeypatch.setattr(daemon.backend, "connect_service", storage)
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-IB",
                "-c",
                _LAUNCH,
                HERE,
                str(child.fileno()),
                shared,
                _PROBE,
                pass_fds=(child.fileno(),),
            )
            child.close()
            service.pid = proc.pid
            job = asyncio.create_task(service._restricted(host, True))
            peer.settimeout(5)

            def reply():
                for expected in (b"b", b"m", b"m", b"m", b"m", b"p"):
                    tag, fds, _, _ = socket.recv_fds(peer, 1, 1, socket.MSG_CMSG_CLOEXEC)
                    assert tag == expected and len(fds) == 1
                    with socket.socket(fileno=fds[0]) as stream:
                        stream.settimeout(3)
                        if tag == b"p":
                            assert b"synthetic" in stream.recv(4096)
                        else:
                            stream.sendall(tag)

            try:
                await asyncio.to_thread(reply)
                assert await asyncio.wait_for(proc.wait(), 5) == 0
                with pytest.raises(PermissionError, match="invalid lane record"):
                    await asyncio.wait_for(job, 2)
            finally:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    asyncio.run(probe())


_PREBOUND = r"""
import os, runpy, socket, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import backend
service = runpy.run_path(sys.argv[3])
# Redirect only the test state directory, in an otherwise disposable process.
def state(name):
    assert name == '/state'
    return Path('.')
backend.Path = state
service['_listener'].__wrapped__.__globals__['Path'] = state
os.closerange(3, 65536)
assert os.open('/dev/null', os.O_RDONLY) == 3
backend.RESTRICTED = True
backend._prebind()
backend._filter(backend._libseccomp(), service=True)
for fd, name in enumerate(backend.LISTENERS,4):
    assert os.get_inheritable(fd)
    with service['_listener'](name) as listener:
        assert listener.fileno() == fd
        assert listener.getsockname() == name
        listener.listen(2)
        assert Path(name).stat().st_mode & 0o777 == 0o606
    assert not Path(name).exists()
"""


def test_prebound_listener_lifecycle(tmp_path):
    subprocess.run(
        [
            sys.executable,
            "-IB",
            "-c",
            _PREBOUND,
            HERE,
            HERE.parents[1] / "account-runtime",
            HERE.parent / "service.py",
        ],
        cwd=tmp_path,
        env={"EAR_PREBOUND": "plain"},
        check=True,
        timeout=20,
    )
