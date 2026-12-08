"""Managed directory + real UDS + two private material stores, synthetic SDK peers."""

import asyncio
import hashlib
import json
import socket
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import uvicorn
from ear_api.account_directory import AccountDirectory
from ear_api.device_config import configured_sidecar
from ear_api.device_purge import request_from_api
from ear_api.device_socket import SocketExchangeError, socket_app
from ear_device_exchange import ExchangeError, sdk
from ear_device_exchange.wire import parse_submission


def private_dir(path):
    path.mkdir(mode=0o700)
    return path


def config(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return str(path)


class SDK:
    def __init__(self, profile):
        self.profile = profile
        self._commands = SimpleNamespace(seen={})
        self.trusted = set()
        self._invite = None

    async def start(self):
        for name in ("device.key", "trust.sqlite3"):
            f = self.profile / name
            f.touch(mode=0o600, exist_ok=True)

    async def close(self):
        pass

    def create_invite(self, expires_in):
        self._invite = "synthetic"
        return "earlink-pair:synthetic"

    def peers(self):
        return [SimpleNamespace(endpoint_id=p) for p in self.trusted]

    def remove_peer(self, peer):
        self.trusted.discard(peer)


def setup(tmp, monkeypatch, *, real_sdk=False):
    anchor = private_dir(tmp / "directory")
    monkeypatch.setattr("ear_api.device_purge._API_DIRECTORY", anchor)
    directory = AccountDirectory(anchor / "accounts.json")
    owner = directory.bootstrap(subject="owner").credential
    alice = directory.create(owner, subject="alice").credential
    directory.create(owner, subject="noroute")
    state = private_dir(tmp / "state")
    private_dir(state / "exchange")
    routes = private_dir(state / "inboxes")
    accounts = {}
    for subject in ("owner", "alice"):
        route = private_dir(routes / hashlib.sha256(subject.encode()).hexdigest())
        accounts[subject] = {"root": str(route), "audio_target": "speech"}
    path = config(
        state / "exchange.json",
        {"state_dir": str(state / "exchange"), "accounts": accounts, "bind": "127.0.0.1:0"},
    )
    for s in ("alice", "owner"):
        directory.request_initialization(owner if s == "owner" else alice)
        assert directory.finish_initialization(s, ready=True)
    exchange, handler = configured_sidecar(
        path, origin="https://ear.example.invalid", directory=directory
    )
    if not real_sdk:
        monkeypatch.setattr(sdk, "build_sdk", lambda _, profile: SDK(profile))
    return directory, owner, exchange, handler, accounts


def test_guarded_two_household_sidecar_purge(tmp_path, monkeypatch):
    directory, owner, exchange, handler, accounts = setup(tmp_path, monkeypatch)
    path = tmp_path / "devices.sock"
    if len(str(path)) >= 107:
        pytest.fail("test needs a short AF_UNIX path")
    secret = "s" * 43
    monkeypatch.setenv(
        "EAR_API_DEVICE_SOCKET_CONFIG",
        config(tmp_path / "client.json", {"socket_path": str(path), "bearer": secret}),
    )
    monkeypatch.delenv("EAR_API_DEVICE_EXCHANGE_CONFIG", raising=False)

    async def run():
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(16)
            server = uvicorn.Server(
                uvicorn.Config(
                    socket_app(exchange, bearer=secret, retention=handler),
                    lifespan="on",
                    ws="none",
                    proxy_headers=False,
                    access_log=False,
                    log_config=None,
                )
            )
            server_task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not server.started:
                        assert not server_task.done()
                        await asyncio.sleep(0.01)
                await exercise()
            finally:
                server.should_exit = True
                await server_task

    async def invite(subject):
        return parse_qs(urlsplit(str((await exchange.create_invitation(subject))["link"])).query)[
            "token"
        ][0]

    async def enroll(subject, peer):
        token = await invite(subject)
        await exchange.redeem(token, peer, "Synthetic")
        assert await exchange.approve(SimpleNamespace(endpoint_id=peer))
        exchange._server.trusted.add(peer)

    def payload(key):
        body = f"synthetic-audio-{key}".encode()
        return {
            "material": {
                "kind": "recording_audio",
                "version": 1,
                "material_id": key,
                "capture_id": "one",
                "captured_at": "2026-01-01T00:00:00Z",
                "media_type": "audio/mp4",
            },
            "attachment": {
                "name": "one.m4a",
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            },
        }, body

    async def stage(peer, key):
        args, body = payload(key)
        assert await exchange.prepare(peer, args) == {"upload_required": True}
        attachment = parse_submission(args).attachment
        grant = exchange.file_started(peer, SimpleNamespace(**args["attachment"], id=attachment.id))
        p = exchange.state_dir / "incoming" / peer / attachment.id / "files" / attachment.name
        p.parent.mkdir(parents=True)
        p.write_bytes(body)
        return grant, args, p

    async def exercise():
        alice, bob = "a" * 64, "b" * 64
        await enroll("alice", alice)
        await enroll("owner", bob)
        for peer in (alice, bob):
            grant, args, _ = await stage(peer, "one")
            exchange.file_finished(grant)
            assert (await exchange.submit(peer, args))["state"] == "accepted"
        grant, _, partial = await stage(alice, "two")
        other, _, other_partial = await stage(bob, "other")
        exchange.file_finished(other)
        stale = await invite("alice")
        await exchange.redeem(await invite("alice"), "c" * 64, "Pending")
        other_invitation = await invite("owner")
        owner_devices = await exchange.list_devices("owner")
        key = exchange.state_dir / "sdk/device.key"
        key_identity = key.stat().st_ino
        live_rev = directory.read_account(owner, subject="alice").revision

        async def call(action, revision, proof=None, subject="alice", physical="alice"):
            return await asyncio.to_thread(
                request_from_api, subject, physical, revision, action, proof
            )

        with pytest.raises(SocketExchangeError, match="forbidden"):
            await call("remove", live_rev, "0" * 64)
        removed_only = directory.remove(owner, subject="alice", expected_revision=live_rev)
        with pytest.raises(SocketExchangeError, match="forbidden"):
            await call("capture", removed_only.revision)
        rec = directory.request_purge(
            owner, subject="alice", expected_revision=removed_only.revision, confirm_subject="alice"
        )
        rev = rec.revision
        for revision, physical in ((rev - 1, "alice"), (rev, "owner")):
            with pytest.raises(SocketExchangeError, match="forbidden"):
                await call("capture", revision, physical=physical)
        proof = (await call("capture", rev))["proof"]
        with pytest.raises(SocketExchangeError, match="forbidden"):
            await call("remove", rev, "0" * 64)
        assert alice in exchange._server.trusted and partial.exists()
        assert not (await call("absent", rev, proof))["absent"]
        # Deliberately keep one SDK stream admitted across revocation. Removal
        # disconnects it, never unlinks a live writer or acknowledges it as drained.
        with pytest.raises(SocketExchangeError, match="busy"):
            await call("remove", rev, proof)
        assert partial.exists() and other_partial.exists()
        with pytest.raises(ExchangeError, match="forbidden"):
            exchange.file_finished(grant)
        assert not partial.exists()
        assert not await exchange.approve(SimpleNamespace(endpoint_id="c" * 64))
        with pytest.raises(ExchangeError, match="invalid_invitation"):
            await exchange.redeem(stale, "d" * 64, "Expired")
        assert (await call("remove", rev, proof)) == {"removed": True}
        assert (await call("absent", rev, proof)) == {"absent": True}
        assert (await call("capture", rev))["proof"] == proof
        assert (await call("remove", rev, proof)) == {"removed": True}
        assert not (await exchange.list_devices("alice"))
        assert key.stat().st_ino == key_identity
        assert (await exchange.list_devices("owner")) == owner_devices and other_partial.exists()
        assert (await exchange.redeem(other_invitation, "e" * 64, "Owner"))["device_id"]
        assert (await exchange.prepare(bob, payload("one")[0]))["receipt"]["duplicate"]
        for subject, count in [("alice", 0), ("owner", 1)]:
            with closing(
                sqlite3.connect(Path(accounts[subject]["root"]) / "materials.sqlite3")
            ) as db:
                assert db.execute("SELECT count(*) FROM materials_v1").fetchone() == (count,)
        rec = directory.request_purge(
            owner, subject="noroute", expected_revision=1, confirm_subject="noroute"
        )

        def unlikely():
            return hashlib.sha256(b"noroute").hexdigest()

        orphan = Path(accounts["alice"]["root"]).parent / unlikely()
        orphan.mkdir(mode=0o700)
        with pytest.raises(SocketExchangeError, match="unavailable"):
            await call("capture", rec.revision, subject="noroute", physical="noroute")
        assert orphan.resolve() == Path(accounts["alice"]["root"]).parent / unlikely()
        orphan.rmdir()
        p = (await call("capture", rec.revision, subject="noroute", physical="noroute"))["proof"]
        assert (await call("absent", rec.revision, p, subject="noroute", physical="noroute"))[
            "absent"
        ]

    asyncio.run(run())


def test_pinned_sdk_two_live_sessions(tmp_path, monkeypatch):
    import base64
    from uuid import uuid4

    iroh = pytest.importorskip("iroh")
    pytest.importorskip("earlink")
    from earlink.wire import DATA_ALPN, PAIR_ALPN, read_frame, write_frame  # pyright: ignore[reportMissingImports]

    directory, owner, x, handler, _ = setup(tmp_path, monkeypatch, real_sdk=True)
    assert handler is not None
    phones = []

    async def pair(subject):
        phone = await iroh.Endpoint.bind(
            iroh.EndpointOptions(
                preset=iroh.preset_minimal(),
                relay_mode=iroh.RelayMode.disabled(),
                bind_addr="127.0.0.1:0",
            )
        )
        phones.append(phone)
        invitation = str((await x.create_invitation(subject))["link"])
        token = parse_qs(urlsplit(invitation).query)["token"][0]
        invite = (await x.redeem(token, str(phone.id()), "Synthetic"))["invite"].removeprefix(
            "earlink-pair:"
        )
        desc = json.loads(base64.urlsafe_b64decode(invite + "=" * (-len(invite) % 4)))
        remote = iroh.EndpointAddr(
            iroh.EndpointId.from_string(desc["id"]),
            None,
            [s for s in desc["addrs"] if s.startswith("127.0.0.1:")],
        )
        pairing = await phone.connect(remote, PAIR_ALPN)
        handshake = await pairing.open_bi()
        await write_frame(
            handshake.send(), {"type": "pair", "invite": desc["invite"], "name": "Phone"}
        )
        assert (await read_frame(handshake.recv()))["type"] == "paired"
        pairing.close(0, b"paired")
        session = await phone.connect(remote, DATA_ALPN)
        ctrl = await session.open_bi()
        await write_frame(ctrl.send(), {"type": "hello"})
        assert (await read_frame(ctrl.recv()))["type"] == "hello"
        return session, ctrl

    async def run():
        await x.start()
        try:
            async with asyncio.timeout(20):
                alice, _ = await pair("alice")
                _, bob = await pair("owner")
                rev = directory.read_account(owner, subject="alice").revision
                rec = directory.request_purge(
                    owner, subject="alice", expected_revision=rev, confirm_subject="alice"
                )
                i = (tmp_path / "directory").stat()

                async def retention(action: str, proof: str | None = None):
                    return await handler(
                        logical="alice",
                        physical="alice",
                        directory_id=[i.st_dev, i.st_ino],
                        revision=rec.revision,
                        action=action,
                        proof=proof,
                    )

                proof = (await retention("capture"))["proof"]
                assert await retention("remove", proof) == {"removed": True}
                assert await retention("absent", proof) == {"absent": True}
                while alice.close_reason() is None:
                    await asyncio.sleep(0.01)
                assert [row.endpoint_id for row in x._server.peers()] == [str(phones[1].id())]
                # Sibling's original connection still works, without re-enrolling.
                import time

                await write_frame(
                    bob.send(),
                    {
                        "type": "command",
                        "id": uuid4().hex,
                        "action": "ping",
                        "args": {},
                        "expires_at": int(time.time() * 1000) + 5000,
                    },
                )
                assert (await read_frame(bob.recv()))["ok"] is True
                before = x._server.endpoint_id
                await x.close()
                await x.start()
                assert x._server.endpoint_id == before
                assert [row.endpoint_id for row in x._server.peers()] == [str(phones[1].id())]
                assert await retention("absent", proof) == {"absent": True}
        finally:
            for phone in phones:
                await phone.close()
            await x.close()

    asyncio.run(run())
