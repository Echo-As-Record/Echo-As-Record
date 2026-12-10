"""Image-selected service probe. No production credentials or deployment-specific addresses."""

import asyncio
import errno
import json
import os
import socket
import sqlite3
import sys
import threading
from contextlib import AsyncExitStack, closing
from functools import partial
from pathlib import Path


def journal(marker: bytes) -> bytes:
    assert threading.current_thread() is not threading.main_thread()
    db = Path("/state/journal.sqlite3")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("pragma journal_mode=WAL").fetchone() == ("wal",)
        with conn:
            conn.execute("create table if not exists marker (v blob primary key)")
            conn.execute("insert or ignore into marker values (?)", (marker,))
        assert conn.execute("select count(*) from marker").fetchone() == (1,)
        return conn.execute("select v from marker").fetchone()[0]


def denied(operation):
    try:
        operation()
    except OSError as exc:
        assert exc.errno in {errno.EACCES, errno.EPERM}, exc.errno
    else:
        raise AssertionError("unexpected access")


def verify_boundary(uid: int, foreign: int, other: str):
    assert os.getresuid() == os.getresgid() == (uid,) * 3 and not os.getgroups()
    assert sys.flags.isolated and os.getcwd() == "/state"
    assert not os.environ.get("AMBIENT_TEST") and not Path("/proc").exists()
    assert not Path(f"/pool/{foreign}/grants/lane.json").exists()
    assert not Path(f"/pool/{foreign}/state/journal.sqlite3").exists()
    assert not Path(f"/pool/{foreign}/state/storage.sock").exists()
    denied(lambda: os.setuid(0))
    denied(lambda: os.kill(os.getpid(), 0))
    denied(os.fork)
    denied(lambda: Path("/grants/lane.json").write_text("changed"))
    denied(lambda: Path("/grants/lane.json").chmod(0o600))
    denied(lambda: Path("/grants/broker.sock").unlink())
    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK):
        denied(lambda family=family: socket.socket(family, socket.SOCK_STREAM))
    for kind in (socket.SOCK_DGRAM, socket.SOCK_SEQPACKET):
        denied(lambda kind=kind: socket.socket(socket.AF_UNIX, kind))
        denied(lambda kind=kind: socket.socketpair(socket.AF_UNIX, kind))
    with socket.socket(socket.AF_UNIX) as client:
        # The other process has already bound this abstract socket, and it remains open.
        denied(lambda: client.connect("\0" + other))
    one, two = socket.socketpair()
    with one, two:
        one.sendall(b"S")
        assert two.recv(1) == b"S"
        denied(lambda: one.sendmsg([b"denied"]))
        denied(lambda: two.recvmsg(1))


async def serve(marker, stop, role, reader, writer):
    try:
        async with asyncio.timeout(5):
            cmd = await reader.readexactly(1)
            if role == "control" and cmd == b"X":
                writer.write(b"ok")
                await writer.drain()
                stop.set()
            elif cmd == b"R":
                writer.write(role.encode() + b":" + await asyncio.to_thread(journal, marker))
                await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def main():
    config = json.loads(Path("/grants/lane.json").read_bytes())
    uid, marker = config["uid"], bytes.fromhex(config["marker"])
    stop = asyncio.Event()
    assert await asyncio.to_thread(journal, marker) == marker
    async with AsyncExitStack() as stack:
        for role in ("storage", "gateway", "control", "abstract"):
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            path = "/state/" + role + ".sock"
            if role == "abstract":
                sock.bind("\0" + config["abstract"])
            else:
                sock.bind(path)
                os.chmod(path, 0o606)
            sock.listen(8)
            await stack.enter_async_context(
                await asyncio.start_unix_server(partial(serve, marker, stop, role), sock=sock)
            )
        # Positive control: our own abstract listener can be reached inside this scope.
        reader, writer = await asyncio.open_unix_connection("\0" + config["abstract"])
        writer.write(b"R")
        await writer.drain()
        assert await reader.read() == b"abstract:" + marker
        writer.close()
        await writer.wait_closed()
        os.write(3, b"listening")
        assert os.read(3, 20) == b"check"
        verify_boundary(uid, config["foreign"], config["foreign_abstract"])
        for service in (".s.PGSQL.5432", "broker.sock"):
            reader, writer = await asyncio.open_unix_connection("/grants/" + service)
            writer.write(marker)
            await writer.drain()
            assert await reader.readexactly(len(marker)) == marker[::-1]
            writer.close()
            await writer.wait_closed()
        os.write(3, b"isolated")
        async with asyncio.timeout(20):
            await stop.wait()
    # The worker owns these exact leaves throughout this one disposable invocation.
    for role in ("storage", "gateway", "control"):
        Path(f"/state/{role}.sock").unlink()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        # No credential, message or filename in diagnostic output.
        import traceback

        frame = traceback.extract_tb(exc.__traceback__)[-1]
        os.write(
            3, f"error:{type(exc).__name__}:{frame.lineno}:{getattr(exc, 'errno', None)}".encode()
        )
        raise SystemExit(1) from None
