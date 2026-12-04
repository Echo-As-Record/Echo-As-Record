"""Disposable Linux prototype: one protected UNIX socket to one fixed local Storage port.

This is not a provisioner or a service unit. Only use a synthetic backend:
production would first need to tie endpoint ownership to the Storage lifecycle.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import signal
import socket
import struct
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from ear_api.interaction_paths import _directory

_PEER = struct.Struct("iII")
_MAX_CONNECTIONS = 16
_BACKLOG = 16
_CONNECT_SECONDS = 2
_CONNECTION_SECONDS = 75
_BUFFER_BYTES = 32 * 1024


@contextmanager
def _listener(root: Path, name: str, peer_uid: int) -> Iterator[socket.socket]:
    with (
        _directory(root, trusted_parents=True, metadata_only=True) as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server,
    ):
        parent = os.fstat(directory)
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o067:
            raise ValueError("unsafe bridge socket directory")
        bound = f"/proc/self/fd/{directory}/{name}"
        # Never replace an existing name, including a stale file or symlink.
        server.bind(bound)
        inode = os.stat(name, dir_fd=directory, follow_symlinks=False)
        try:
            os.chmod(bound, 0o600)
            subprocess.run(
                [
                    "/usr/bin/setfacl",
                    "--set",
                    f"u::rw-,u:{peer_uid}:-w-,g::---,m::-w-,o::---",
                    "--",
                    bound,
                ],
                pass_fds=(directory,),
                timeout=2,
                check=True,
                capture_output=True,
            )
            server.listen(_BACKLOG)
            server.setblocking(False)
            yield server
        finally:
            with suppress(FileNotFoundError):
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if (current.st_dev, current.st_ino) == (inode.st_dev, inode.st_ino):
                    os.unlink(name, dir_fd=directory)


async def _forward(source: socket.socket, target: socket.socket) -> None:
    loop = asyncio.get_running_loop()
    while data := await loop.sock_recv(source, _BUFFER_BYTES):
        await loop.sock_sendall(target, data)
    target.shutdown(socket.SHUT_WR)


async def _connect(peer: socket.socket, port: int, peer_uid: int) -> None:
    with peer, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as upstream:
        try:
            _, uid, _ = _PEER.unpack(
                peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size)
            )
            if uid != peer_uid:
                return
            upstream.setblocking(False)
            async with asyncio.timeout(_CONNECT_SECONDS):
                await asyncio.get_running_loop().sock_connect(upstream, ("127.0.0.1", port))
            async with asyncio.timeout(_CONNECTION_SECONDS), asyncio.TaskGroup() as tasks:
                tasks.create_task(_forward(peer, upstream))
                tasks.create_task(_forward(upstream, peer))
        except* (OSError, TimeoutError):
            pass  # Transport failure: do not log request or response data, or retry.


async def serve(root: Path, subject: str, port: int, peer_uid: int) -> None:
    if (
        not root.name
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject)
        or type(port) is not int
        or not 1024 <= port <= 65535
        or type(peer_uid) is not int
        or not 1 <= peer_uid < 2**32 - 1
    ):
        raise ValueError("invalid bridge configuration")
    loop = asyncio.get_running_loop()
    active: set[asyncio.Task[None]] = set()
    with _listener(root, f"{subject}.sock", peer_uid) as listener:
        try:
            while True:
                peer, _ = await loop.sock_accept(listener)
                if len(active) >= _MAX_CONNECTIONS:
                    peer.close()
                    await asyncio.sleep(0)
                    continue
                task = asyncio.create_task(_connect(peer, port, peer_uid))
                active.add(task)
                task.add_done_callback(active.discard)
                # Also close if shutdown cancels the task before it first runs.
                task.add_done_callback(lambda _, connection=peer: connection.close())
                # An always-readable listener must not starve the active pumps.
                await asyncio.sleep(0)
        finally:
            remaining = tuple(active)
            for task in remaining:
                task.cancel()
            await asyncio.gather(*remaining, return_exceptions=True)


async def _main(root: Path, subject: str, port: int, peer_uid: int) -> None:
    owner = asyncio.current_task()
    assert owner is not None
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, owner.cancel)
    with suppress(asyncio.CancelledError):
        await serve(root, subject, port, peer_uid)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket-directory", type=Path, required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--storage-port", type=int, required=True)
    parser.add_argument("--peer-uid", type=int, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(_main(args.socket_directory, args.subject, args.storage_port, args.peer_uid))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print("Storage socket prototype unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
