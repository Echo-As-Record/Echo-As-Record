"""Opt-in real iroh/relay test. Never connects to the public relay."""

import asyncio
import base64
import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("earlink")
import iroh  # pyright: ignore[reportMissingImports]
from ear_ingest.earlink import control
from earlink.transfer import send_file  # pyright: ignore[reportMissingImports]
from earlink.wire import DATA_ALPN, PAIR_ALPN, read_frame, write_frame  # pyright: ignore[reportMissingImports]


def test_local_relay_restart(tmp_path):
    relay = os.environ.get("EAR_TEST_EARLINK_RELAY")
    if not relay:
        pytest.skip("Set EAR_TEST_EARLINK_RELAY to an isolated loopback HTTP relay")
    url = urlsplit(relay)
    assert url.scheme == "http" and url.hostname == "127.0.0.1"
    # macOS AF_UNIX paths must fit sockaddr_un, unlike pytest's long temporary roots.
    with tempfile.TemporaryDirectory(prefix="ear-e2e-", dir="/tmp") as temporary:
        asyncio.run(exercise(Path(temporary).resolve(), relay))


async def exercise(root, relay):
    loop = asyncio.get_running_loop()
    assert isinstance(loop, asyncio.BaseEventLoop)
    iroh.iroh_ffi.uniffi_set_event_loop(loop)
    relays = iroh.RelayMap.empty()
    relays.insert(iroh.RelayConfig(url=relay))
    phone = await iroh.Endpoint.bind(
        iroh.EndpointOptions(
            preset=iroh.preset_minimal(),
            relay_mode=iroh.RelayMode.custom(relays),
            bind_addr="127.0.0.1:0",
        )
    )
    profile = root / "server"
    config = root / "devices.json"
    spool = root / "native"
    config.write_text(
        json.dumps(
            {
                str(phone.id()): {
                    "account": "synthetic-account",
                    "device": "synthetic-phone",
                    "root": str(spool),
                    "after": "2026-01-01T00:00:00Z",
                }
            }
        )
    )
    config.chmod(0o600)
    audio = root / "segment.m4a"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=16000:cl=mono",
            "-t",
            "1",
            "-c:a",
            "aac",
            str(audio),
        ],
        check=True,
    )
    context = root / "context.jsonl.gz"
    context.write_bytes(gzip.compress(b'{"type":"baseline","context":{"battery":50}}\n'))
    cmd = [
        sys.executable,
        "-m",
        "ear_ingest.earlink",
        "--state-dir",
        str(profile),
        "serve",
        "--devices",
        str(config),
        "--relay",
        relay,
        "--bind",
        "127.0.0.1:0",
    ]
    log = (root / "server.log").open("wb")
    process = None

    async def start():
        process = await asyncio.create_subprocess_exec(*cmd, stdout=log, stderr=log)
        for _ in range(200):
            if process.returncode is not None:
                raise AssertionError((root / "server.log").read_text())
            try:
                status = await control(profile, "status", None)
                return process, status
            except (OSError, ValueError):
                await asyncio.sleep(0.05)
        raise AssertionError("server did not become ready")

    async def connect(identifier):
        # No direct addresses: initial discovery/handshake must use the local relay.
        addr = iroh.EndpointAddr(iroh.EndpointId.from_string(identifier), relay, [])
        connection = await phone.connect(addr, DATA_ALPN)
        stream = await connection.open_bi()
        await write_frame(stream.send(), {"type": "hello"})
        assert (await read_frame(stream.recv()))["type"] == "hello"
        return connection, stream

    async def imported(stream, request):
        await write_frame(
            stream.send(),
            {
                "type": "command",
                "id": uuid.uuid4().hex,
                "action": "recording.import",
                "args": request,
                "expires_at": int(time.time() * 1000) + 30000,
            },
        )
        reply = await read_frame(stream.recv())
        assert reply["ok"] is True
        return reply["value"]

    try:
        async with asyncio.timeout(90):
            process, status = await start()
            identifier = status["endpoint_id"]
            # A second CLI service must fail without disturbing the active socket/identity.
            second = await asyncio.create_subprocess_exec(*cmd, stdout=log, stderr=log)
            assert await second.wait() == 1
            assert (await control(profile, "status", None))["endpoint_id"] == identifier
            invite_cli = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "ear_ingest.earlink",
                "--state-dir",
                str(profile),
                "invite",
                stdout=asyncio.subprocess.PIPE,
                stderr=log,
            )
            output, _ = await invite_cli.communicate()
            assert invite_cli.returncode == 0
            lines = output.decode().splitlines()
            assert len(lines) > 2  # Text plus the terminal QR rendering.
            wire = lines[0].removeprefix("earlink-pair:")
            invitation = json.loads(base64.urlsafe_b64decode(wire + "=" * (-len(wire) % 4)))
            assert "Server" in invitation["name"]
            pairing = await phone.connect(
                iroh.EndpointAddr(iroh.EndpointId.from_string(identifier), relay, []), PAIR_ALPN
            )
            pair_stream = await pairing.open_bi()
            await write_frame(
                pair_stream.send(),
                {"type": "pair", "invite": invitation["invite"], "name": "Synthetic Phone"},
            )
            pending = []
            for _ in range(100):
                pending = await control(profile, "pairing.list", None)
                if pending:
                    break
                await asyncio.sleep(0.05)
            assert pending
            await control(profile, "pairing.approve", pending[0]["request"])
            assert (await read_frame(pair_stream.recv()))["type"] == "paired"
            pairing.close(0, b"done")
            connection, stream = await connect(identifier)
            a = await send_file(connection, audio)
            c = await send_file(connection, context)
            assert not spool.exists()  # File acknowledgement is not durable native intake.
            request = {
                "id": "b" * 32,
                "audio": a.id,
                "context": c.id,
                "started_at_ms": 1800000000000,
                "ended_at_ms": 1800000001000,
            }
            expected = {"id": request["id"], "imported": True}
            assert await imported(stream, request) == expected
            receipt = (await control(profile, "status", None))["imports"][0]
            assert receipt["imported"] is True
            with sqlite3.connect(spool / "intake.sqlite3") as db:
                rows = db.execute("SELECT digest,kind,state FROM jobs ORDER BY kind").fetchall()
            assert rows == [
                (hashlib.sha256(audio.read_bytes()).hexdigest(), "audio", "queued"),
                (hashlib.sha256(context.read_bytes()).hexdigest(), "context", "archived"),
            ]
            connection.close(0, b"retry")
            connection, stream = await connect(identifier)
            assert await imported(stream, request) == expected
            connection.close(0, b"restart")
            process.kill()  # Crash after durable receipt; retain identity/trust/intake.
            assert await process.wait() == -9
            process, restarted = await start()
            assert restarted["endpoint_id"] == identifier
            assert restarted["imports"][0] == receipt
            connection, stream = await connect(identifier)
            assert (await send_file(connection, audio)).id == a.id
            assert (await send_file(connection, context)).id == c.id
            assert await imported(stream, request) == expected
            assert (await imported(stream, {**request, "context": None}))["error"] == "conflict"
            assert (await control(profile, "status", None))["imports"][0] == receipt
            assert (profile / "device.key").stat().st_mode & 0o777 == 0o600
            assert (profile / "control.sock").stat().st_mode & 0o777 == 0o600
            assert (await control(profile, "remove", str(phone.id())))["removed"] is True
            assert await control(profile, "peers", None) == []
            connection.close(0, b"done")
            print(
                "EARLINK E2E: local relay, operator pairing, native audio/context receipts, "
                "disconnect/restart retry, conflict and removal passed"
            )
    finally:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            await process.wait()
        await phone.close()
        log.close()
