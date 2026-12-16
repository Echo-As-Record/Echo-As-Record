"""Non-root client for the networkless Compose jail owner."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from .bridge import Bridge, broker_socket, peer, unix


def _request(document: dict, endpoint: Path = Path("/link/control.sock")) -> socket.socket:
    link = unix(endpoint, uid=0)
    try:
        if peer(link)[2] != 0:
            raise ValueError("untrusted jail supervisor")
        link.settimeout(15)
        link.sendall(json.dumps(document, separators=(",", ":")).encode() + b"\n")
        return link
    except BaseException:
        link.close()
        raise


def _check(sock: socket.socket, *, start: bool = False):
    since = time.monotonic()
    result = "transport"
    try:
        reply = sock.recv(3, socket.MSG_WAITALL)
        if reply != b"ok\n":
            result = "rejected" if reply == b"no\n" else "invalid-ack"
            raise RuntimeError("jail request rejected")
        result = "accepted"
    except TimeoutError:
        result = "timeout"
        raise
    finally:
        if start:
            elapsed = int((time.monotonic() - since) * 1000)
            with suppress(OSError, ValueError):
                print(f"account lease-ack elapsed_ms={elapsed} result={result}", file=sys.stderr)


def ping(endpoint: Path = Path("/link/control.sock")):
    with _request({"op": "ping"}, endpoint) as sock:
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
def compose_worker(
    pg,
    lane,
    grant,
    resume,
    broker,
    storage,
    gateway,
    *,
    endpoint: Path = Path("/link/control.sock"),
    publication: tuple[str, str] | None = None,
    model_endpoint: Path | None = None,
):
    claim = lane.plan.claim
    start = {"op": "start", "claim": claim, "grant": grant, "resume": resume}
    if model_endpoint is not None:
        if model_endpoint != lane.root / "model-provider.sock":
            raise ValueError("unexpected account model endpoint")
        start["model_port"] = True  # The jail owner receives no path, URL or model key.
    if publication is not None:
        from ear_contracts import is_id
        from ear_contracts.native_audio import NATIVE_PROFILE

        if (
            type(publication) is not tuple
            or len(publication) != 2
            or any(type(value) is not str for value in publication)
            or not is_id(publication[0])
            or not NATIVE_PROFILE.fullmatch(publication[1])
            or any(publication[1] == grant[key] for key in ("password", "broker", "writer"))
        ):
            raise ValueError("invalid publication policy")
        start["publication"] = {"principal": publication[0], "profile": publication[1]}

    def connect(op):
        with _request({"op": op, "claim": claim}, endpoint) as sock:
            sock.settimeout(2)
            return _receive(sock, (b"s",))[1]

    with _request(start, endpoint) as lease, Bridge() as bridge:
        _check(lease, start=True)
        lease.setblocking(False)

        def accept():
            try:
                tag, stream = _receive(
                    lease, (b"p", b"b", b"m") if model_endpoint else (b"p", b"b")
                )
            except BlockingIOError:
                return
            except (OSError, ValueError):
                bridge.failed.set()
                bridge.loop.remove_reader(lease.fileno())
                return
            if tag == b"m" and model_endpoint is not None:
                bridge.handle(stream, lambda path=model_endpoint: unix(path, uid=os.getuid()))
            elif tag == b"p":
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
