"""A jailed service must return the entire HTTP receipt under socket backpressure."""

from __future__ import annotations

import asyncio
import errno
import json
import socket
from asyncio import selector_events
from pathlib import Path

from starlette.responses import Response
from uvicorn.protocols.http.h11_impl import H11Protocol


def test_large_receipt_without_sendmsg(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/account-runtime"))
    from deploy.portable import service

    receipt = json.dumps({"results": [{"index": i, "outcome": "written"} for i in range(12000)]})
    payload = receipt.encode()
    denied = partial = 0
    plain_send = socket.socket.send

    def deny_sendmsg(*args):
        nonlocal denied
        denied += 1
        raise PermissionError(errno.EPERM, "denied by worker policy")

    def observe_send(sock, data, *args):
        nonlocal partial
        sent = plain_send(sock, data, *args)
        if sent < len(data):
            partial += 1
        return sent

    async def app(scope, receive, send):
        await Response(payload, media_type="application/json")(scope, receive, send)

    async def serve_probe(policy):
        loop = asyncio.get_running_loop()
        server = service._server(app)
        server.config.load()
        left, right = socket.socketpair()
        with left, right:
            left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            right.setblocking(False)
            transport, _ = await loop.create_connection(
                lambda: H11Protocol(
                    config=server.config, server_state=server.server_state, app_state={}
                ),
                sock=left,
            )
            try:
                async with asyncio.timeout(5):
                    await loop.sock_sendall(
                        right, b"GET /receipt HTTP/1.1\r\nHost: local\r\nConnection: close\r\n\r\n"
                    )
                    received = bytearray()
                    while chunk := await loop.sock_recv(right, 65536):
                        received.extend(chunk)
                header, _, body = received.partition(b"\r\n\r\n")
                assert header.startswith(b"HTTP/1.1 200 ")
                assert body == payload
            finally:
                transport.close()

    monkeypatch.setattr(socket.socket, "sendmsg", deny_sendmsg)
    monkeypatch.setattr(socket.socket, "send", observe_send)
    # Model Linux capability detection before the isolated worker starts; also
    # restore the process-wide selector setting when the in-process test ends.
    monkeypatch.setattr(selector_events, "_HAS_SENDMSG", True)
    monkeypatch.setattr(service, "serve", serve_probe)
    service._run_worker(None)
    assert partial > 0
    assert denied == 0
