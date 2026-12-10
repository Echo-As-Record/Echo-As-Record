"""Disposable service fixture, not a protocol implementation or readiness signal."""

import asyncio
import json
import os
import socket
import sqlite3
from contextlib import AsyncExitStack, closing
from functools import partial
from pathlib import Path


def journal(writer: bytes) -> bytes:
    directory = Path("/state/journal")
    directory.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(directory / "journal.sqlite3")) as db:
        db.execute("pragma journal_mode=WAL")
        with db:
            db.execute("create table if not exists fixture (marker blob primary key)")
            db.execute("insert or ignore into fixture values (?)", (writer,))
        assert db.execute("select count(*) from fixture").fetchone() == (1,)
        return db.execute("select marker from fixture").fetchone()[0]


async def respond(role, marker, stop, reader, writer):
    try:
        request = await asyncio.wait_for(reader.readline(), 4)
        if role == "control" and request == b"stop\n":
            writer.write(b"ok\n")
            stop.set()
        elif request == b"read\n":
            writer.write(role.encode() + b":" + marker)
        else:
            raise AssertionError("bad proof request")
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


async def main():
    grant = json.loads(Path("/grants/lane.json").read_bytes())
    for name, field in ((".s.PGSQL.5432", "password"), ("broker.sock", "broker")):
        reader, writer = await asyncio.open_unix_connection("/grants/" + name)
        token = grant[field].encode()
        writer.write(token)
        await writer.drain()
        assert await reader.readexactly(len(token)) == token[::-1]
        writer.close()
        await writer.wait_closed()
    marker = await asyncio.to_thread(journal, grant["writer"].encode())
    stop = asyncio.Event()
    async with AsyncExitStack() as stack:
        for role in ("storage", "gateway", "control"):
            path = "/state/" + role + ".sock"
            sock = stack.enter_context(socket.socket(socket.AF_UNIX))
            sock.bind(path)
            os.chmod(path, 0o606)
            sock.listen(8)
            await stack.enter_async_context(
                await asyncio.start_unix_server(partial(respond, role, marker, stop), sock=sock)
            )
        await stop.wait()
    # Deliberately retain stale nodes to exercise exact, lease-scoped recovery.


if __name__ == "__main__":
    asyncio.run(main())
