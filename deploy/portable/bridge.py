"""Fixed per-claim byte streams. No endpoint or routing input from the payload."""

from __future__ import annotations

import asyncio
import os
import socket
import stat
import struct
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from subprocess import Popen

from ear_api.interaction_paths import require_private_settings_root


def peer(sock: socket.socket) -> tuple[int, int, int]:
    return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))


@contextmanager
def listener(path: Path):
    require_private_settings_root(path.parent)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        fd = os.open(path.parent, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            sock.bind(f"/proc/self/fd/{fd}/{path.name}")
        finally:
            os.close(fd)
        identity = path.lstat()
        try:
            path.chmod(0o600)
            sock.listen(64)
            sock.setblocking(False)
            yield sock
        finally:
            if os.path.samestat(path.lstat(), identity):
                path.unlink()


def unix(path: Path, *, uid: int) -> socket.socket:
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        info = os.fstat(fd)
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != uid or info.st_nlink != 1:
            raise ValueError("unsafe endpoint")
        sock.settimeout(2)
        sock.connect(f"/proc/self/fd/{fd}")
        if peer(sock)[1] != uid:
            raise ValueError("unexpected peer")
        return sock
    except BaseException:
        sock.close()
        raise
    finally:
        os.close(fd)


def broker_socket(process: Popen, port: int) -> socket.socket:
    # A trusted managed_broker has already established this exact exclusive
    # listener. Do not release any bytes if ownership ended during connect.
    sock = socket.create_connection(("127.0.0.1", port), timeout=2)
    if process.poll() is not None:
        sock.close()
        raise ConnectionError("broker exited")
    return sock


async def _copy(source: socket.socket, target: socket.socket):
    loop = asyncio.get_running_loop()
    while data := await loop.sock_recv(source, 65536):
        await loop.sock_sendall(target, data)
    target.shutdown(socket.SHUT_WR)


async def _pair(source: socket.socket, connect: Callable[[], socket.socket]):
    with source:
        try:
            with connect() as target:
                source.setblocking(False)
                target.setblocking(False)
                async with asyncio.TaskGroup() as group:
                    group.create_task(_copy(source, target))
                    group.create_task(_copy(target, source))
        except* (OSError, ValueError, RuntimeError):
            pass  # Close only this pair. No retries, fallback route or payload logs.


class Bridge:
    """One event loop per live lane, bounded number of concurrent streams."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.connections: set[asyncio.Task] = set()
        self.failed = threading.Event()

    def _run(self):
        try:
            self.loop.run_forever()
        finally:
            self.failed.set()
            pending = asyncio.all_tasks(self.loop)
            for task in pending:
                task.cancel()
            if pending:
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.close()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=6)
        if self.thread.is_alive():
            raise RuntimeError("bridge did not stop")

    def handle(self, stream: socket.socket, connect: Callable[[], socket.socket]):
        if len(self.connections) >= 160:
            stream.close()
            return
        task = self.loop.create_task(_pair(stream, connect))
        self.connections.add(task)
        task.add_done_callback(self.connections.discard)

    def route(self, server: socket.socket, connect: Callable[[], socket.socket], *, uid: int):
        def accept():
            try:
                stream, _ = server.accept()
            except BlockingIOError:
                return
            if peer(stream)[1] != uid:
                stream.close()
                return
            self.handle(stream, connect)

        self.loop.call_soon_threadsafe(self.loop.add_reader, server.fileno(), accept)
