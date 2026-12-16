"""Deterministic scheduling checks without root, real grants, or slow image copies."""

import asyncio
import json
import os
import runpy
import socket
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

HERE = Path(__file__).resolve()
OWNER = HERE.parents[1] / "deploy/portable/compose-isolation"
CLAIM = "a" * 24
START = {"op": "start", "claim": CLAIM, "resume": True, "grant": "synthetic-private"}


def test_ledger_writer_does_not_block_leases(tmp_path):
    # Fork only in a fresh, single-threaded interpreter. A synchronous regression
    # gets a bounded failure, not a hung test runner waiting on the gate.
    run = subprocess.run(
        [sys.executable, "-IBS", HERE], cwd=tmp_path, capture_output=True, timeout=15
    )
    assert run.returncode == 0, run.stderr
    assert b"account bound elapsed_ms=" in run.stderr
    assert b"account image-verification-failed elapsed_ms=" in run.stderr
    assert b"account database-connect-timeout elapsed_ms=" in run.stderr
    assert b"synthetic-private" not in run.stderr and CLAIM.encode() not in run.stderr


async def _exercise():
    daemon = SimpleNamespace(**runpy.run_path(str(OWNER / "daemon.py")))
    loop = asyncio.get_running_loop()
    with ExitStack() as stack:
        gate = stack.enter_context(socket.socket(socket.AF_UNIX))
        gate.bind("gate")
        gate.listen()
        gate.setblocking(False)
        locks = tuple(stack.enter_context(open(name, "xb")).fileno() for name in ("one", "two"))
        parent = os.getpid()

        def bind(claim, grant, resume, image):
            assert os.getpid() != parent and image == "synthetic" and resume
            assert all(os.fstat(fd).st_ino for fd in locks)
            assert not any(
                p.readlink().as_posix().startswith("socket:")
                for p in Path("/proc/self/fd").iterdir()
                if p.is_symlink()
            )
            if claim != CLAIM:
                raise daemon.ledger.ImageError(grant)
            with socket.socket(socket.AF_UNIX) as held:
                held.settimeout(5)
                held.connect("gate")
                held.sendall(str(os.getpid()).encode())
                assert held.recv(1) == b"+"
            return 20001

        daemon.ledger.runtime_digest = lambda _: "synthetic"
        daemon.ledger.bind = bind
        server = daemon.Server(locks)

        # Stub the privileged control handshake; exercise the real dispatch and
        # descriptor transfer even when the test user's UID and GID differ.
        async def request(conn):
            return json.loads(await loop.sock_recv(conn, 4096))

        daemon.Server.handle.__globals__["_read"] = request

        def start(data):
            left, right = socket.socketpair()
            stack.enter_context(right)
            left.setblocking(False)
            right.setblocking(False)
            right.sendall(json.dumps(data).encode())
            return asyncio.create_task(server.handle(left)), right

        async def hold():
            task, client = start(START)
            writer, _ = await loop.sock_accept(gate)
            stack.enter_context(writer)
            pid = int(await loop.sock_recv(writer, 32))
            return task, client, writer, pid

        original = daemon.Lease.run
        daemon.Lease.run = AsyncMock()
        first, _, held, _ = await hold()
        other, rejected = start(START | {"claim": "b" * 24})
        duplicate, refused = start(START)
        await duplicate
        assert await loop.sock_recv(refused, 3) == b"no\n"
        assert server.pending == {CLAIM, "b" * 24} and not other.done()
        probe, reply = start({"op": "ping"})
        await probe
        assert await loop.sock_recv(reply, 3) == b"ok\n"
        await _forward(daemon, stack)
        assert not first.done() and not other.done()
        held.sendall(b"+")
        await asyncio.gather(first, other)
        assert await loop.sock_recv(rejected, 3) == b"no\n"
        daemon.Lease.run.assert_awaited_once()

        # Cancellation, a lost caller and shutdown cannot leave a writer running,
        # publish an orphan lease or allow a queued start to run after shutdown.
        first, _, _, pid = await hold()
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        assert first.cancelled() and not server.writer.locked()
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
        else:
            raise AssertionError("unreaped ledger writer")
        first, client, held, _ = await hold()
        client.close()
        held.sendall(b"+")
        await first
        first, _, held, _ = await hold()
        queued, _ = start(START | {"claim": "c" * 24})
        await asyncio.sleep(0)
        assert "c" * 24 in server.pending
        server.closing = True
        held.sendall(b"+")
        await asyncio.gather(first, queued)
        daemon.Lease.run.assert_awaited_once()
        assert not server.pending and not server.leases
        daemon.Lease.run = original
        await _worker_status(daemon, stack)


async def _forward(daemon, stack):
    control, bridge = socket.socketpair()
    channel, worker = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    for sock in (control, bridge, channel, worker):
        stack.enter_context(sock)
    daemon.backend.authenticated_read = lambda sock, *_: sock.recv(1)
    task = asyncio.create_task(daemon.Lease(20000, control)._restricted(channel, True))
    try:
        for tag in (b"p", b"b", b"m"):
            worker.sendall(tag)
            ready = asyncio.Event()
            loop = asyncio.get_running_loop()
            loop.add_reader(worker, ready.set)
            try:
                await ready.wait()
            finally:
                loop.remove_reader(worker)
            streams = []
            for conn in (bridge, worker):
                packet, (fd,), _, _ = socket.recv_fds(conn, 1, 1)
                streams.append(stack.enter_context(socket.socket(fileno=fd)))
                assert packet == tag
            streams[0].sendall(tag)
            assert streams[1].recv(1) == tag
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _worker_status(daemon, stack):
    control, bridge = socket.socketpair()
    channel, worker = socket.socketpair()
    for sock in (control, bridge, channel, worker):
        stack.enter_context(sock)
    control.setblocking(False)

    def spawn(*_, **kwargs):
        pid = os.fork()
        if not pid:
            os._exit(70)
        return pid, channel

    daemon.backend.RESTRICTED = True
    daemon.backend.spawn_service = spawn
    await daemon.Lease(20000, control).run()
    assert bridge.recv(3) == b"ok\n"


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(_exercise(), timeout=10))
