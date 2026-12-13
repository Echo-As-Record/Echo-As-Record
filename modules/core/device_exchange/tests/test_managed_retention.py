"""Fresh pinned worker generation; synthetic SDK/storage/directory, no real accounts."""

import asyncio
import io
import json
import sqlite3
import threading
from contextlib import asynccontextmanager, closing
from types import SimpleNamespace

import pytest
from ear_api import device_never
from ear_api.account_directory import AccountDirectory
from ear_contracts.source_material import Material
from ear_device_exchange import managed_retention as retention
from ear_device_exchange import sdk
from ear_device_exchange.managed_layout import _TRUST_SCHEMA, ManagedLayout, PurgeRoots, identity
from ear_device_exchange.registry import Device, ExchangeError
from ear_device_exchange.service import DeviceExchange
from ear_materials import Policy, Route


class SDK:
    endpoint_id = "f" * 64

    def __init__(self, profile):
        self.profile = profile
        self._commands = SimpleNamespace(seen={})

    async def start(self):
        for name in ("device.key", ".listener.sqlite3", "trust.sqlite3"):
            (self.profile / name).touch(mode=0o600)
        self.db = sqlite3.connect(self.profile / "trust.sqlite3")
        if not self.db.execute("SELECT 1 FROM sqlite_schema").fetchone():
            self.db.executescript(_TRUST_SCHEMA)
            with self.db:
                self.db.execute("INSERT INTO local_identity VALUES (?)", (self.endpoint_id,))

    async def close(self):
        self.db.close()

    def peers(self):
        return [
            SimpleNamespace(endpoint_id=r[0]) for r in self.db.execute("SELECT id FROM trusted")
        ]

    def remove_peer(self, peer):
        with self.db:
            self.db.execute("DELETE FROM trusted WHERE id=?", (peer,))


def private(path):
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(sdk, "build_sdk", lambda _, profile: SDK(profile))
    state = private(tmp_path / "state")
    materials = private(tmp_path / "materials")
    anchor = private(tmp_path / "directory")
    device_never.initialize(private(tmp_path / "api-config"), anchor, profile=device_never.MANAGED)
    gen = json.loads((anchor / device_never.TWIN).read_bytes())["generation"]
    manifest = state / "purge-layout.json"
    manifest.touch(mode=0o600)
    manifest.write_text(json.dumps({"version": 1, "generation": gen}) + "\n")
    pins = PurgeRoots(
        state=identity(state), materials=identity(materials), layout=identity(manifest)
    )
    directory = AccountDirectory(anchor / "accounts.json")
    admin = directory.bootstrap(subject="owner").credential
    for subject in ("alice", "bob", "unused"):
        account = directory.create(admin, subject=subject)
        directory.request_initialization(account.credential)
        assert directory.finish_initialization(subject, ready=True)

    def open_worker():
        layout = ManagedLayout(state, materials, pins, gen, lambda: None)
        x = DeviceExchange(
            state,
            managed_layout=layout,
            origin="https://test.invalid",
            resolve_route=lambda *_: pytest.fail(),
        )
        return x, retention.ManagedRetention(x, layout, directory, anchor, "speech")

    def pending(subject):
        rec = directory.request_purge(
            admin,
            subject=subject,
            confirm_subject=subject,
            expected_revision=directory.read_account(admin, subject=subject).revision,
        )
        return {
            "logical": subject,
            "physical": subject,
            "revision": rec.revision,
            "directory_id": list(identity(anchor)),
        }

    @asynccontextmanager
    async def running():
        exchange, handler = open_worker()
        await exchange.start()
        try:
            yield exchange, handler
        finally:
            await handler.drain()
            await exchange.close()

    return SimpleNamespace(
        state=state,
        materials=materials,
        anchor=anchor,
        manifest=manifest,
        running=running,
        open=open_worker,
        pending=pending,
    )


def enroll(x, layout, subject, key, *, desktop=False):
    device_id = ("desktop_" if desktop else "") + key * 32
    device = Device(device_id, key * 64, subject, "Synthetic", 1)
    x._running().activate(device)
    with x._server.db:
        x._server.db.execute("INSERT INTO trusted VALUES (?,?)", (device.endpoint_id, device.name))
    inbox = layout.route(subject)
    audio = Material.model_validate(
        {
            "kind": "recording_audio",
            "version": 1,
            "material_id": "one",
            "captured_at": "2026-01-01T00:00:00Z",
            "media_type": "audio/mp4",
        }
    )
    source = ("desktop:" if desktop else "phone:") + device.device_id
    route = Route(source=source, kind=audio.kind, versions=(1,), target="speech", max_bytes=64)
    inbox.accept(source, audio, io.BytesIO(subject.encode()), Policy([route]))
    return inbox.root / "materials.sqlite3"


def payload(db):
    with closing(sqlite3.connect(db)) as connection:
        return connection.execute("SELECT source,payload FROM materials_v1").fetchall()


@pytest.mark.parametrize("desktop", [False, True])
def test_two_users_proofs_busy_and_idempotency(fixture, desktop):
    async def run():
        async with fixture.running() as (x, h):
            a = enroll(x, h.layout, "alice", "a", desktop=desktop)
            b = enroll(x, h.layout, "bob", "b")
            await x.create_invitation("alice", device_type="desktop")
            sibling = payload(b)
            at, bt, ut = (fixture.pending(s) for s in ("alice", "bob", "unused"))
            ap, bp, up = (
                await h(action="capture", **at),
                await h(action="capture", **bt),
                await h(action="capture", **ut),
            )
            assert len({p["proof"] for p in (ap, bp, up)}) == 3
            assert await h(action="absent", **ut, **up) == {"absent": True}
            for invalid in (
                {"proof": bp["proof"]},
                {"revision": at["revision"] - 1},
                {"physical": "bob"},
                {"directory_id": [0, 0]},
            ):
                with pytest.raises(ExchangeError, match="forbidden"):
                    await h(action="remove", **(at | ap | invalid))
            staged = x._incoming / ("a" * 64) / ("0" * 32) / "data.part"
            staged.parent.mkdir(parents=True)
            staged.write_bytes(b"partial")
            job = object()
            x._jobs[job] = "a" * 64
            with pytest.raises(ExchangeError, match="busy"):
                await h(action="remove", **at, **ap)
            assert (
                staged.exists() and payload(b) == sibling and x._running().purge_endpoints("alice")
            )
            del x._jobs[job]
            assert h.directory.finish_purge(
                "alice", physical="alice", expected_revision=at["revision"], success=False
            )
            old = at
            at = fixture.pending("alice")
            assert at["revision"] > old["revision"] and await h(action="capture", **at) == ap
            with pytest.raises(ExchangeError, match="forbidden"):
                await h(action="remove", **old, **ap)
            for _ in range(2):
                assert await h(action="remove", **at, **ap) == {"removed": True}
                assert await h(action="absent", **at, **ap) == {"absent": True}
                assert await h(action="capture", **at) == ap
            assert not staged.exists() and not payload(a) and payload(b) == sibling
            assert [p.endpoint_id for p in x._server.peers()] == ["b" * 64]
            assert not await x.list_devices("alice") and len(await x.list_devices("bob")) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "fault",
    [
        "new-layout",
        "route-missing",
        "orphan-route",
        "missing-registry",
        "trust-trigger",
        "changed-generation",
        "foreign-material",
        "unknown-material",
        "foreign-staging",
    ],
)
def test_scope_faults_never_authorize_erasure(fixture, tmp_path, fault):
    async def run():
        async with fixture.running() as (x, h):
            a, b = enroll(x, h.layout, "alice", "a"), enroll(x, h.layout, "bob", "b")
            sibling = payload(b)
            ticket = fixture.pending("alice")
            proof = await h(action="capture", **ticket)
            if fault == "trust-trigger":
                x._server.db.execute(
                    "CREATE TRIGGER foreign_erase AFTER DELETE ON trusted "
                    "BEGIN DELETE FROM trusted; END"
                )
            elif fault == "changed-generation":
                (fixture.anchor / device_never.TWIN).rename(tmp_path / "old-marker")
            elif fault == "foreign-material":
                with closing(sqlite3.connect(a)) as db, db:
                    db.execute("UPDATE materials_v1 SET source=?", (sibling[0][0],))
            elif fault == "unknown-material":
                (a.parent / "unrecognized").touch()
            elif fault == "foreign-staging":
                (x._incoming / ("e" * 64)).mkdir()
            elif fault == "new-layout":
                fixture.manifest.rename(tmp_path / "saved-layout")
                fixture.manifest.touch(mode=0o600)
                fixture.manifest.write_bytes((tmp_path / "saved-layout").read_bytes())
            elif fault == "route-missing":
                a.parent.rename(tmp_path / "saved-route")
            elif fault == "missing-registry":
                (fixture.state / "devices.sqlite3").rename(tmp_path / "old-registry")
            else:
                (fixture.materials / ("e" * 64)).mkdir(mode=0o700)
            for action in ("capture", "absent", "remove"):
                with pytest.raises(ExchangeError):
                    await h(action=action, **ticket, **({} if action == "capture" else proof))
            assert payload(b) == sibling and len(x._server.peers()) == 2
        if fault in {
            "route-missing",
            "new-layout",
            "missing-registry",
            "orphan-route",
            "trust-trigger",
            "foreign-staging",
        }:
            x, _ = fixture.open()
            with pytest.raises((ExchangeError, OSError)):
                await x.start()
            assert not x._registry and not x._server
            if fault == "missing-registry":
                assert not (fixture.state / "devices.sqlite3").exists()

    asyncio.run(run())


def test_cancelled_client_keeps_busy_and_shutdown_drains(fixture, monkeypatch):
    async def run():
        async with fixture.running() as (x, h):
            enroll(x, h.layout, "alice", "a")
            at, bt = fixture.pending("alice"), fixture.pending("bob")
            ap = await h(action="capture", **at)
            active, release = threading.Event(), threading.Event()
            original = retention.device_materials_empty

            def held(*args, **kwargs):
                active.set()
                assert release.wait(5)
                return original(*args, **kwargs)

            monkeypatch.setattr(retention, "device_materials_empty", held)
            client = asyncio.create_task(h(action="remove", **at, **ap))
            try:
                assert await asyncio.to_thread(active.wait, 5)
                client.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await client
                with pytest.raises(ExchangeError, match="busy"):
                    await h(action="absent", **at, **ap)
                assert (await h(action="capture", **bt))["proof"] != ap["proof"]
                draining = asyncio.create_task(h.drain())
                await asyncio.sleep(0)
                assert not draining.done()
                with pytest.raises(ExchangeError, match="unavailable"):
                    await h(action="capture", **bt)
            finally:
                release.set()
            await draining
            assert not x._running().purge_endpoints("alice") and not h.busy

    asyncio.run(run())


def test_initialized_generation_cannot_restart_as_empty(fixture, tmp_path):
    async def run():
        genesis = fixture.manifest.read_bytes()
        async with fixture.running() as (x, h):
            enroll(x, h.layout, "alice", "a")
        # Simulate media/operator loss while preserving the configured root and
        # manifest inodes: even restoring the original header is not new genesis.
        backup = private(tmp_path / "synthetic-backup")
        for root in (fixture.state, fixture.materials):
            for p in root.iterdir():
                if p.name not in ("exchange.lock", fixture.manifest.name):
                    p.rename(backup / p.name)
        fixture.manifest.write_bytes(genesis)
        x, _ = fixture.open()
        with pytest.raises(FileExistsError):
            await x.start()
        assert not (fixture.state / "devices.sqlite3").exists() and not x._server

    asyncio.run(run())
