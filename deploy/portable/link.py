"""Non-root client for the networkless Compose jail owner."""

from __future__ import annotations

import json
import os
import socket
from contextlib import contextmanager
from pathlib import Path

from .bridge import Bridge, broker_socket, peer, unix


def _request(document: dict) -> socket.socket:
    link = unix(Path("/link/control.sock"), uid=0)
    try:
        if peer(link)[2] != 0:
            raise ValueError("untrusted jail supervisor")
        link.settimeout(15)
        link.sendall(json.dumps(document, separators=(",", ":")).encode() + b"\n")
        return link
    except BaseException:
        link.close()
        raise


def _check(sock: socket.socket):
    if sock.recv(3, socket.MSG_WAITALL) != b"ok\n":
        raise RuntimeError("jail request rejected")


def ping():
    with _request({"op": "ping"}) as sock:
        _check(sock)


def _receive(link: socket.socket, allowed: tuple[bytes, ...]):
    tag, fds, flags, _ = socket.recv_fds(link, 1, 1, socket.MSG_CMSG_CLOEXEC)
    try:
        if tag not in allowed or len(fds) != 1 or flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC):
            raise ConnectionError("invalid worker descriptor")
        stream = socket.socket(fileno=fds[0])
        fds.clear()
        if stream.family != socket.AF_UNIX or stream.type != socket.SOCK_STREAM:
            stream.close()
            raise ConnectionError("invalid worker connection")
        return tag, stream
    finally:
        for fd in fds:
            os.close(fd)


@contextmanager
def compose_worker(pg, lane, grant, resume, broker, storage, gateway):
    claim = lane.plan.claim

    def connect(op):
        with _request({"op": op, "claim": claim}) as sock:
            sock.settimeout(2)
            return _receive(sock, (b"s",))[1]

    with (
        _request({"op": "start", "claim": claim, "grant": grant, "resume": resume}) as lease,
        Bridge() as bridge,
    ):
        _check(lease)
        lease.setblocking(False)

        def accept():
            try:
                tag, stream = _receive(lease, (b"p", b"b"))
            except BlockingIOError:
                return
            except (OSError, ValueError):
                bridge.failed.set()
                bridge.loop.remove_reader(lease.fileno())
                return
            if tag == b"p":
                bridge.handle(stream, lambda: unix(pg / ".s.PGSQL.5432", uid=os.getuid()))
            else:
                bridge.handle(stream, lambda: broker_socket(broker, lane.plan.nats_port))

        bridge.loop.call_soon_threadsafe(bridge.loop.add_reader, lease.fileno(), accept)
        bridge.route(storage, lambda: connect("storage"), uid=os.getuid())
        bridge.route(gateway, lambda: connect("gateway"), uid=os.getuid())

        def check():
            if bridge.failed.is_set():
                raise RuntimeError("lost worker lease")

        yield check
