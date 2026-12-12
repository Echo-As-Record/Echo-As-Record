"""Local packaged worker. Synthetic accounts, private UDS, loopback Iroh; no deployment."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import os
import socket
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import asynccontextmanager, closing
from importlib.metadata import distribution
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from ear_api import device_never
from ear_api.account_directory import AccountDirectory
from ear_api.device_socket import SocketExchange, SocketExchangeError
from ear_contracts.source_material import Material
from ear_device_exchange.registry import Device, ExchangeError, Registry
from ear_device_exchange.worker import WorkerConfig, _listener, _managed_exchange, _ManagedRoutes
from ear_materials import Inbox, MaterialConflict, MaterialRejected, Policy
from ear_materials.originals import OriginalRequest


def private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def config(path: Path, data: dict) -> Path:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(data, stream)
    return path


def test_package_owns_console_entry():
    entries = distribution("ear-device-exchange").entry_points.select(
        group="console_scripts", name="ear-device-exchange-worker"
    )
    assert [ep.value for ep in entries] == ["ear_device_exchange.worker:main"]


@pytest.fixture
def short_socket_path():
    with tempfile.TemporaryDirectory(prefix="ear-dx-") as root:
        yield Path(root) / "rpc"


def test_exclusive_worker_and_refuse_unowned_socket(short_socket_path):
    path = short_socket_path
    with _listener(path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with pytest.raises(BlockingIOError), _listener(path):
            pytest.fail("concurrent worker")
    assert not path.exists()
    # Even an orphaned 0600 UDS is not ours to remove based solely on uid/mode.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as legacy:
        legacy.bind(str(path))
        path.chmod(0o600)
    # A foreign socket on the same directory could recycle the old inode. Clean shutdown
    # should therefore leave no persistent stale-socket claim.
    with pytest.raises(ValueError, match="foreign"), _listener(path):
        pytest.fail("unowned socket accepted")
    assert stat.S_ISSOCK(path.stat().st_mode)


def test_managed_routes_are_live_disjoint_and_subject_scoped(tmp_path):
    materials = private(tmp_path / "materials")
    state = private(tmp_path / "state")
    directory = private(tmp_path / "directory") / "accounts.json"
    rpc = private(tmp_path / "rpc") / "sock"
    configs = private(tmp_path / "cfg")
    worker_json = config(configs / "worker.json", {})
    exchange_json = config(configs / "exchange.json", {})
    settings = WorkerConfig.model_validate(
        {
            "socket_path": rpc,
            "directory_file": directory,
            "origin": "https://example.invalid",
            "bearer": "b" * 43,
            "exchange_config": exchange_json,
        }
    )
    routes = _ManagedRoutes.model_validate(
        {
            "materials_root": materials,
            "state_dir": state,
            "bind": "127.0.0.1:0",
            "audio_target": "speech",
        }
    )
    with pytest.raises(ValueError, match="disjoint"):
        _managed_exchange(
            settings, routes.model_copy(update={"materials_root": state}), worker_json
        )
    exchange = _managed_exchange(settings, routes, worker_json)
    exchange._registry = registry = Registry(state)
    d = AccountDirectory(directory)
    admin = d.bootstrap(subject="admin").credential
    m = Material.model_validate(
        {
            "kind": "recording_audio",
            "version": 1,
            "material_id": "audio",
            "media_type": "audio/mp4",
            "captured_at": "2026-01-01T00:00:00Z",
        }
    )
    listing = OriginalRequest(op="list")
    for invalid in ("admin", "../escape", "absent"):
        with pytest.raises(ExchangeError, match="forbidden"):
            exchange.resolve_route(invalid, "phone:fixture", m)
        with pytest.raises(ExchangeError, match="forbidden"):
            asyncio.run(exchange.list_materials(invalid, None))
        with pytest.raises(ExchangeError, match="forbidden"):
            asyncio.run(exchange.originals(invalid, listing))
    for cursor in json.loads('[true,false,0,-1,1.0,"1",9223372036854775808]'):
        with pytest.raises(ExchangeError, match="invalid_request"):
            asyncio.run(exchange.list_materials("alice", cursor))
    assert not list(materials.iterdir())
    for subject in ("alice", "bob"):
        a = d.create(admin, subject=subject)
        d.request_initialization(a.credential)
        assert d.finish_initialization(subject, ready=True)
        empty = {"items": [], "next_before": None}
        assert asyncio.run(exchange.list_materials(subject, None)) == empty
        assert asyncio.run(exchange.originals(subject, listing)) == empty
        for missing in (
            OriginalRequest(op="detail", id=str(uuid4())),
            OriginalRequest(op="chunk", id=str(uuid4()), length=1),
            OriginalRequest(op="delete", id=str(uuid4())),
        ):
            with pytest.raises(ExchangeError, match="not_found"):
                asyncio.run(exchange.originals(subject, missing))
        assert not (materials / hashlib.sha256(subject.encode()).hexdigest()).exists()
        device = Device(
            uuid4().hex, hashlib.sha256(subject.encode()).hexdigest(), subject, "synthetic", 1
        )
        registry.activate(device)
        source = "phone:" + device.device_id
        inbox, route = exchange.resolve_route(subject, source, m)
        assert route is not None and not isinstance(route, Policy)
        receipt = inbox.accept(source, m, BytesIO(b"synthetic"), Policy([route]))
        # A row not owned by a registered device must not leak from a shared/misrouted inbox.
        _, stray = exchange.resolve_route(subject, "phone:other", m)
        assert stray is not None and not isinstance(stray, Policy)
        foreign = inbox.accept("phone:other", m, BytesIO(b"private"), Policy([stray]))
        expected = {
            "items": [
                dict(
                    id=receipt.id,
                    kind=m.kind,
                    media_type=m.media_type,
                    captured_at=m.captured_at,
                    ended_at=None,
                    size=9,
                    state="accepted",
                )
            ],
            "next_before": None,
        }
        assert asyncio.run(exchange.list_materials(subject, None)) == expected
        item = expected["items"][0] | {"source": source, "version": 1}
        assert asyncio.run(exchange.originals(subject, listing)) == {
            "items": [item],
            "next_before": None,
        }
        for denied in (
            OriginalRequest(op="list", source="phone:other"),
            OriginalRequest(op="detail", id=foreign.id),
            OriginalRequest(op="chunk", id=foreign.id, length=1),
            OriginalRequest(op="delete", id=foreign.id),
        ):
            with pytest.raises(ExchangeError, match="not_found"):
                asyncio.run(exchange.originals(subject, denied))
        registry.revoke(subject, device.device_id, 2)
        detail = OriginalRequest(op="detail", id=receipt.id)
        assert asyncio.run(exchange.originals(subject, detail)) == item
        assert asyncio.run(exchange.list_materials(subject, None)) == expected
        registry.activate(device)
        # The cache is empty after a restart. Reading must not need a fresh upload.
        reopened = _managed_exchange(settings, routes, worker_json)
        reopened._registry = registry
        assert asyncio.run(reopened.list_materials(subject, None)) == expected
        chunk = OriginalRequest(op="chunk", id=receipt.id, offset=1, length=3)
        assert asyncio.run(reopened.originals(subject, chunk)) == {
            "data": base64.b64encode(b"ynt").decode()
        }
        delete = OriginalRequest(op="delete", id=receipt.id)
        with pytest.raises(ExchangeError, match="conflict"):
            asyncio.run(reopened.originals(subject, delete))
        assert inbox.deliver_once("speech", lambda *_: None) == "dispatched"
        assert asyncio.run(reopened.originals(subject, delete)) == {}
        assert asyncio.run(reopened.originals(subject, delete)) == {}
        assert asyncio.run(reopened.originals(subject, listing)) == empty
        with pytest.raises(ExchangeError, match="not_found"):
            asyncio.run(reopened.originals(subject, chunk))
        assert inbox.root == materials / hashlib.sha256(subject.encode()).hexdigest()
        assert stat.S_IMODE(inbox.root.stat().st_mode) == 0o700
        d.disable(admin, subject=subject, expected_revision=d.authenticate(a.credential).revision)
        with pytest.raises(ExchangeError, match="forbidden"):
            exchange.resolve_route(subject, "phone:fixture", m)
        with pytest.raises(ExchangeError, match="forbidden"):
            asyncio.run(reopened.list_materials(subject, None))
        with pytest.raises(ExchangeError, match="forbidden"):
            asyncio.run(reopened.originals(subject, detail))
    assert len(list(materials.iterdir())) == 2


@pytest.mark.parametrize("purge", [False, True], ids=["legacy", "scoped-purge"])
def test_process_pair_restart_reconnect_and_material_idempotence(
    tmp_path, short_socket_path, purge
):
    iroh = pytest.importorskip("iroh")
    pytest.importorskip("earlink")
    from earlink.transfer import send_file  # pyright: ignore[reportMissingImports]
    from earlink.wire import (  # pyright: ignore[reportMissingImports]
        DATA_ALPN,
        PAIR_ALPN,
        read_frame,
        write_frame,
    )

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        bind = f"127.0.0.1:{s.getsockname()[1]}"
    root = private(tmp_path / "materials")
    state = private(tmp_path / "endpoint")
    directory_file = private(tmp_path / "directory") / "accounts.json"
    scope = {}
    if purge:
        device_never.initialize(
            private(tmp_path / "api-config"), directory_file.parent, profile=device_never.MANAGED
        )
        generation = json.loads((directory_file.parent / device_never.TWIN).read_bytes())[
            "generation"
        ]
        manifest = config(state / "purge-layout.json", {"version": 1, "generation": generation})
        with manifest.open("ab") as stream:
            stream.write(b"\n")
        scope = {
            "purge_generation": generation,
            "purge_roots": {
                k: [p.stat().st_dev, p.stat().st_ino]
                for k, p in (("state", state), ("materials", root), ("layout", manifest))
            },
        }
    directory = AccountDirectory(directory_file)
    admin = directory.bootstrap(subject="owner").credential
    cfg = private(tmp_path / "config")
    exchange_file = config(
        cfg / "exchange.json",
        {
            **scope,
            "state_dir": str(state),
            "bind": bind,
            "audio_target": "speech",
            "materials_root": str(root),
        },
    )
    # Avoid sockaddr_un's small path limit even with long --basetemp paths.
    rpc = short_socket_path
    bearer = "a" * 43
    settings = config(
        cfg / "worker.json",
        {
            "socket_path": str(rpc),
            "bearer": bearer,
            "origin": "https://example.invalid",
            "directory_file": str(directory_file),
            "exchange_config": str(exchange_file),
        },
    )
    proxy = SocketExchange(rpc, bearer=bearer, timeout=2)

    @asynccontextmanager
    async def running():
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-IB",
            "-m",
            "ear_device_exchange.worker",
            str(settings),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(15):
                while True:
                    if process.returncode is not None:
                        assert process.stderr
                        raise AssertionError(
                            f"worker stopped: {(await process.stderr.read())[-2048:]!r}"
                        )
                    try:
                        if (await proxy.check_admin_settings())["service"] == "running":
                            break
                    except SocketExchangeError:
                        pass
                    await asyncio.sleep(0.025)
            yield process
        finally:
            if process.returncode is None:
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except TimeoutError:
                process.kill()
                await process.wait()
                raise

    async def open_data(phone, addr):
        conn = await phone.connect(addr, DATA_ALPN)
        stream = await conn.open_bi()
        await write_frame(stream.send(), {"type": "hello"})
        assert (await read_frame(stream.recv()))["type"] == "hello"

        async def command(action, args):
            await write_frame(
                stream.send(),
                {
                    "type": "command",
                    "id": uuid4().hex,
                    "expires_at": int(time.time() * 1000) + 10000,
                    "action": action,
                    "args": args,
                },
            )
            reply = await read_frame(stream.recv())
            assert reply["ok"] is True
            return reply["value"]

        return conn, command

    def material(path: Path, context: bool):
        return {
            "material": {
                "kind": "recording_context" if context else "recording_audio",
                "version": 1,
                "material_id": "context" if context else "audio",
                "captured_at": "2026-01-01T00:00:00Z",
                "ended_at": "2026-01-01T00:00:01Z",
                "media_type": "application/gzip" if context else "audio/mp4",
                "capture_id": "worker-fixture",
            },
            "attachment": {
                "name": path.name,
                "size": path.stat().st_size,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            },
        }

    async def run():
        await proxy.start()
        # UniFFI callbacks target a process-wide loop. The other SDK test's loop may
        # already be closed; attach the synthetic client to this running loop.
        iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())
        phone = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=iroh.preset_minimal(),
                relay_mode=iroh.RelayMode.disabled(),
                bind_addr="127.0.0.1:0",
            )
        )
        audio, context = tmp_path / "synthetic.m4a", tmp_path / "synthetic.jsonl.gz"
        audio.write_bytes(b"synthetic worker fixture; no transcription")
        context.write_bytes(gzip.compress(b'{"type":"baseline","context":{}}\n'))
        receipts = []
        try:
            async with running() as first:
                # New accounts after the worker starts require no route regeneration or restart.
                alice = directory.create(admin, subject="alice")
                bob = directory.create(admin, subject="bob")
                for subject in ("missing", "alice"):
                    with pytest.raises(SocketExchangeError, match="forbidden"):
                        await proxy.create_invitation(subject)
                for account in (alice, bob):
                    assert directory.request_initialization(account.credential) == "pending"
                    assert directory.finish_initialization(account.account.subject, ready=True)
                empty = {"items": [], "next_before": None}
                assert await proxy.list_materials("alice", None) == empty
                assert not list(root.iterdir())
                invitation = await proxy.create_invitation("alice")
                token = parse_qs(urlsplit(invitation["link"]).query)["token"][0]
                redeemed = await proxy.redeem(token, str(phone.id()), "Synthetic phone")
                b64 = redeemed["invite"].removeprefix("earlink-pair:")
                descriptor = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
                assert descriptor["relay"] == "" and bind in descriptor["addrs"]
                addr = iroh.EndpointAddr(
                    iroh.EndpointId.from_string(descriptor["id"]), None, [bind]
                )
                pair = await phone.connect(addr, PAIR_ALPN)
                handshake = await pair.open_bi()
                await write_frame(
                    handshake.send(),
                    {"type": "pair", "invite": descriptor["invite"], "name": "Synthetic phone"},
                )
                assert (await read_frame(handshake.recv()))["type"] == "paired"
                pair.close(0, b"paired")
                conn, command = await open_data(phone, addr)
                for path in (audio, context):
                    args = material(path, path == context)
                    assert await command("material.prepare", args) == {"upload_required": True}
                    await send_file(conn, path)
                    receipt = await command("material.submit", args)
                    assert receipt["duplicate"] is False
                    assert receipt["state"] == ("dispatched" if path == context else "accepted")
                    receipts.append((args, receipt))
                assert len({r["id"] for _, r in receipts}) == 2
                page = await proxy.list_materials("alice", None)
                assert [row["id"] for row in page["items"]] == [
                    r["id"] for _, r in reversed(receipts)
                ]
                assert [row["state"] for row in page["items"]] == ["dispatched", "accepted"]
                assert page["next_before"] is None
                assert await proxy.list_materials("bob", None) == empty
                detail = OriginalRequest(op="detail", id=receipts[0][1]["id"])
                assert (await proxy.originals("alice", detail))["source"] == "phone:" + redeemed[
                    "device_id"
                ]
                with pytest.raises(SocketExchangeError, match="not_found"):
                    await proxy.originals("bob", detail)
                assert not await proxy.revoke("bob", redeemed["device_id"])
                assert await proxy.list_devices("bob") == []
                conn.close(0, b"restart")
            assert first.returncode == 0 and not rpc.exists()
            async with running() as second:
                assert second.pid != first.pid
                assert await proxy.list_materials("alice", None) == page
                assert [d["device_id"] for d in await proxy.list_devices("alice")] == [
                    redeemed["device_id"]
                ]
                # No new invite or pair handshake; old server id + address and phone identity.
                conn, command = await open_data(phone, addr)
                for args, receipt in receipts:
                    duplicate = receipt | {"duplicate": True}
                    assert await command("material.prepare", args) == {
                        "upload_required": False,
                        "receipt": duplicate,
                    }
                    assert await command("material.submit", args) == duplicate
                # Stage a *new* upload before revocation. The already-paired live
                # session must not commit it after disable or a pending #70 purge.
                staged = material(audio, False)
                staged["material"]["material_id"] = "staged-before-revoke"
                assert await command("material.prepare", staged) == {"upload_required": True}
                await send_file(conn, audio)
                disabled = directory.disable(
                    admin,
                    subject="alice",
                    expected_revision=directory.authenticate(alice.credential).revision,
                )
                assert await command("material.submit", staged) == {"error": "forbidden"}
                with pytest.raises(SocketExchangeError, match="forbidden"):
                    await proxy.list_materials("alice", None)
                pending = directory.request_purge(
                    admin,
                    subject="alice",
                    expected_revision=disabled.revision,
                    confirm_subject="alice",
                )
                assert pending.purge_state == "pending"
                assert await command("material.submit", staged) == {"error": "forbidden"}
                assert await command("material.prepare", receipts[0][0]) == {"error": "forbidden"}
                ticket = {
                    "logical": "alice",
                    "physical": "alice",
                    "revision": pending.revision,
                    "directory_id": [
                        directory_file.parent.stat().st_dev,
                        directory_file.parent.stat().st_ino,
                    ],
                }
                if purge:
                    proof = await proxy._request("capture", ticket)
                    assert await proxy._request("absent", ticket | proof) == {"absent": False}
                else:
                    with pytest.raises(SocketExchangeError, match="unavailable"):
                        await proxy._request("capture", ticket)
                    proof = {}
                conn.close(0, b"done")
                # Fault injection only against this test's own, already-idle process.
                second.kill()
                await second.wait()
            assert rpc.is_socket()
            async with running() as recovered:
                with pytest.raises(SocketExchangeError, match="forbidden"):
                    await proxy.create_invitation("alice")
                if purge:
                    assert await proxy._request("capture", ticket) == proof
                    for _ in range(2):
                        assert await proxy._request("remove", ticket | proof) == {"removed": True}
                        assert await proxy._request("absent", ticket | proof) == {"absent": True}
                    assert await proxy.list_devices("alice") == []
                    assert await proxy.create_invitation("bob")
            assert recovered.returncode == 0 and not rpc.exists()
            alice_root = root / hashlib.sha256(b"alice").hexdigest()
            assert list(root.iterdir()) == [alice_root]
            with closing(sqlite3.connect(alice_root / "materials.sqlite3")) as db:
                assert db.execute("SELECT count(*) FROM materials_v1").fetchone() == (
                    (0 if purge else 2),
                )
        finally:
            await phone.close()
            await proxy.close()

    async def bounded():
        async with asyncio.timeout(65):
            await run()

    asyncio.run(bounded())


@pytest.mark.parametrize(
    "error,code",
    [(MaterialConflict, "conflict"), (MaterialRejected, "not_found"), (OSError, "unavailable")],
)
def test_originals_errors_and_path_drift_fail_closed(tmp_path, monkeypatch, error, code):
    from contextlib import nullcontext

    from ear_device_exchange import DeviceExchange

    path = private(tmp_path / "account")
    Inbox(path)
    state = private(tmp_path / "state")
    roots = iter([path, None])
    exchange = DeviceExchange(
        state,
        origin="https://example.invalid",
        resolve_route=lambda *_: pytest.fail("write route"),
        admit_account=lambda _: nullcontext(),
        material_root=lambda _: next(roots),
    )
    exchange._registry = Registry(state)
    request = OriginalRequest(op="delete", id=str(uuid4()))
    calls = []

    def fail(_self, request, *, sources):
        calls.append((request, sources))
        raise error("private detail")

    monkeypatch.setattr(Inbox, "originals", fail)
    with pytest.raises(ExchangeError, match=r"^unavailable$"):
        asyncio.run(exchange.originals("alice", request))
    assert not calls
    exchange._material_root = lambda _: path
    with pytest.raises(ExchangeError, match=f"^{code}$"):
        asyncio.run(exchange.originals("alice", request))
    assert calls == [(request, set())]
