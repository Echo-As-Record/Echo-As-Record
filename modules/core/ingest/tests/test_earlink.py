"""Synthetic native intake and pinned EarLink contract tests (optional extra)."""

import asyncio
import gzip
import hashlib
import io
import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime

import pytest

pytest.importorskip("earlink")
from ear_adapter.recording_intake import IntakeStorageError, RecordingIntake
from ear_ingest.earlink import Endpoint, Files, devices
from ear_ingest.earlink_imports import (
    MAX_AUDIO_BYTES,
    MAX_CONTEXT_BYTES,
    Device,
    ImportRejected,
    Imports,
    recording_request,
)
from earlink import PairingRequest  # pyright: ignore[reportMissingImports]
from earlink.server import Peer  # pyright: ignore[reportMissingImports]
from earlink.transfer import FileInfo, derived_file_id  # pyright: ignore[reportMissingImports]
from earlink.wire import ProtocolError  # pyright: ignore[reportMissingImports]

PEER = "a" * 64
START = 1800000000000
AUDIO = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A isom" + b"synthetic"
CONTEXT = gzip.compress(b'{"type":"baseline","context":{"battery":50}}\n')


def store(root, content, name, *, peer=PEER):
    sha = hashlib.sha256(content).hexdigest()
    info = FileInfo(derived_file_id(name, sha), name, len(content), sha)
    directory = root / "received" / peer / info.id
    (directory / "files").mkdir(parents=True, exist_ok=True)
    (directory / "metadata.json").write_text(json.dumps(info.frame()))
    (directory / "files" / name).write_bytes(content)
    return info.id


@pytest.fixture
def setup(tmp_path):
    root = tmp_path.resolve()
    device = Device(
        "synthetic-account", "synthetic-phone", root / "native", datetime(2026, 1, 1, tzinfo=UTC)
    )
    request = {
        "id": "b" * 32,
        "started_at_ms": START,
        "ended_at_ms": START + 1000,
        "audio": store(root, AUDIO, "segment.m4a"),
        "context": store(root, CONTEXT, "context.jsonl.gz"),
    }
    return root, device, request


def endpoint(setup):
    root, device, _ = setup
    service = Endpoint(root, {PEER: device}, relay="http://127.0.0.1:3347", bind="127.0.0.1:0")
    service.server.peers = lambda: [Peer(PEER, "Synthetic", True, None)]
    return service


def jobs(root):
    with sqlite3.connect(root / "intake.sqlite3") as db:
        return db.execute("SELECT id,kind,state,started_at FROM jobs ORDER BY kind").fetchall()


@pytest.mark.parametrize(
    "change",
    [
        {"id": "../x"},
        {"audio": "a"},
        {"context": "c"},
        {"started_at_ms": True},
        {"ended_at_ms": False},
        {"started_at_ms": -1},
        {"ended_at_ms": 0},
        {"ended_at_ms": 253402300800000},
        {"context": 10},
    ],
)
def test_invalid_parameters(setup, change):
    _, _, request = setup
    with pytest.raises(ImportRejected, match="invalid_recording"):
        recording_request({**request, **change})


def test_request_contract(setup):
    _, _, request = setup
    assert recording_request(request) == request
    assert recording_request({**request, "context": None})["context"] is None
    with pytest.raises(ImportRejected):
        recording_request({**request, "context": request["audio"]})
    with pytest.raises(ImportRejected):
        recording_request([])


def test_durable_retry_restart_conflict(setup):
    root, device, request = setup
    imports = Imports(root)
    receipts = imports.accept(PEER, device, request)
    assert set(receipts) == {"richVoice", "phoneContext"}
    records = jobs(device.root)
    assert [r[1:3] for r in records] == [("audio", "queued"), ("context", "archived")]
    assert records[0][3] == "2027-01-15T08:00:00Z"
    assert Imports(root).accept(PEER, device, request) == receipts
    assert jobs(device.root) == records
    for change in (
        {"ended_at_ms": START + 2000},
        {"context": None},
        {"audio": store(root, AUDIO + b"different", "segment.m4a")},
    ):
        with pytest.raises(ImportRejected, match="conflict"):
            Imports(root).accept(PEER, device, {**request, **change})
    assert jobs(device.root) == records


def test_two_paired_phones_isolate_jobs_and_same_phone_reuses_native_receipt(setup):
    from ear_ingest import native

    root, device_a, request = setup
    peer_b = "c" * 64
    device_b = replace(device_a, device="synthetic-phone-b")
    assert store(root, AUDIO, "segment.m4a", peer=peer_b) == request["audio"]
    assert store(root, CONTEXT, "context.jsonl.gz", peer=peer_b) == request["context"]
    service = endpoint(setup)
    service.mappings[peer_b] = device_b
    service.server.peers = lambda: [Peer(peer, "Synthetic", True, None) for peer in (PEER, peer_b)]
    intake = RecordingIntake(device_a.root)
    intake.arm_new_uploads()
    # Client fields cannot claim another authenticated peer's device/channel.
    forged = {
        **request,
        "device": device_b.device,
        "collection_channel_id": "phone:" + device_b.device,
    }
    for peer, payload in ((PEER, forged), (peer_b, request), (PEER, request), (peer_b, request)):
        assert asyncio.run(service.receive(peer, payload)) == {
            "id": request["id"],
            "imported": True,
        }
    receipts = {row["device"]: row["receipts"] for row in service.imports.recent()}
    assert set(receipts) == {device_a.device, device_b.device}
    for key in ("richVoice", "phoneContext"):
        assert (
            receipts[device_a.device][key]["record_id"]
            != receipts[device_b.device][key]["record_id"]
        )
    with intake.worker() as worker:
        first, second = worker.claim(), worker.claim()
        assert first and second and worker.claim() is None
        assert {job.collection_channel_id: job.id for job in (first, second)} == {
            "phone:" + device: result["richVoice"]["record_id"]
            for device, result in receipts.items()
        }
        assert first.relative_path == second.relative_path
    same = native.accept(
        intake,
        io.BytesIO(AUDIO),
        root=device_a.root,
        device=device_a.device,
        group=request["id"],
        index=0,
        record_type="richVoice",
        start=datetime.fromtimestamp(START / 1000, UTC),
        end=datetime.fromtimestamp((START + 1000) / 1000, UTC),
        media="audio/mp4",
    )
    assert same["record_id"] == receipts[device_a.device]["richVoice"]["record_id"]
    assert len(jobs(device_a.root)) == 4  # Two audio jobs and two archived contexts.


def test_partial_receipt_is_not_success_and_recovers(setup, monkeypatch):
    root, device, request = setup
    service = endpoint(setup)
    original = RecordingIntake.accept

    def fail(self, stream, **kwargs):
        if kwargs["kind"] == "context":
            raise IntakeStorageError("synthetic failure")
        return original(self, stream, **kwargs)

    monkeypatch.setattr(RecordingIntake, "accept", fail)
    result = asyncio.run(service.receive(PEER, request))
    assert result == {"id": request["id"], "imported": False, "error": "storage_error"}
    assert len(jobs(device.root)) == 1
    assert service.imports.recent()[0]["imported"] is False
    assert asyncio.run(service.receive(PEER, {**request, "context": None}))["error"] == "conflict"
    monkeypatch.setattr(RecordingIntake, "accept", original)
    assert asyncio.run(endpoint(setup).receive(PEER, request))["imported"] is True
    assert len(jobs(device.root)) == 2
    assert Imports(root).recent()[0]["imported"] is True


def test_wait_for_persistence_and_busy_disconnect(setup, monkeypatch):
    service = endpoint(setup)
    request = setup[2]
    entered, release = threading.Event(), threading.Event()
    original = service.imports.accept

    def wait(*args):
        entered.set()
        release.wait(10)
        return original(*args)

    monkeypatch.setattr(service.imports, "accept", wait)

    async def run():
        task = asyncio.create_task(service.receive(PEER, request))
        await asyncio.to_thread(entered.wait, 5)
        assert not task.done()
        assert (await service.receive(PEER, {**request, "id": "c" * 32}))["error"] == "busy"
        retry = asyncio.create_task(service.receive(PEER, request))
        await asyncio.sleep(0)
        assert not retry.done()
        task.cancel()  # Simulate a command timeout/disconnect; worker remains owned.
        with pytest.raises(asyncio.CancelledError):
            await task
        assert PEER in service.running
        release.set()
        assert (await retry)["imported"] is True
        assert (await service.receive(PEER, request))["imported"] is True

    asyncio.run(run())


@pytest.mark.parametrize(
    "case,expected",
    [
        ("unknown", "device_removed"),
        ("unpaired", "device_removed"),
        ("before", "invalid_recording"),
        ("missing", "missing_files"),
        ("signature", "invalid_recording"),
        ("digest", "invalid_recording"),
        ("gzip", "invalid_recording"),
    ],
)
def test_rejections(setup, case, expected):
    root, device, request = setup
    service = endpoint(setup)
    peer = PEER
    if case == "unknown":
        peer = "c" * 64
    elif case == "unpaired":
        service.server.peers = lambda: []
    elif case == "before":
        service.mappings[PEER] = replace(device, after=datetime(2030, 1, 1, tzinfo=UTC))
    elif case == "missing":
        request["audio"] = "c" * 32
    elif case == "signature":
        request["audio"] = store(root, b"bad" * 30, "bad.m4a")
    elif case == "gzip":
        request["context"] = store(root, gzip.compress(b"not json\n"), "bad.jsonl.gz")
    else:
        (root / "received" / PEER / request["audio"] / "files" / "segment.m4a").write_bytes(
            AUDIO + b"changed"
        )
    assert asyncio.run(service.receive(peer, request))["error"] == expected
    if case != "gzip":
        assert not device.root.exists()


def test_cleanup_preserves_receipts_and_native(setup):
    root, device, request = setup
    imports = Imports(root)
    receipts = imports.accept(PEER, device, request)
    pending = root / "staging" / ".pending-interrupted"
    pending.mkdir()
    (pending / "partial").write_bytes(b"partial")
    assert Imports(root).accept(PEER, device, request) == receipts
    assert not pending.exists()
    assert len(jobs(device.root)) == 2


def test_file_gate_checks_before_writes(setup):
    service = endpoint(setup)
    files = Files(service)

    async def run():
        for peer, name, size in [
            ("c" * 64, "x.m4a", 18),
            (PEER, "x.exe", 18),
            (PEER, "x.m4a", MAX_AUDIO_BYTES + 1),
            (PEER, "x.jsonl.gz", MAX_CONTEXT_BYTES + 1),
        ]:
            with pytest.raises(ProtocolError):
                await files._receive(peer, FileInfo("d" * 32, name, size, "0" * 64), None, None)

    asyncio.run(run())
    assert not (setup[0] / "received" / ("c" * 64)).exists()


def test_config_account_isolation(setup):
    root, device, _ = setup
    config = root / "devices.json"
    mapping = {
        "account": device.account,
        "device": device.device,
        "root": str(device.root),
        "after": "2026-01-01T00:00:00Z",
    }
    config.write_text(json.dumps({PEER: mapping}))
    config.chmod(0o600)
    assert devices(config)[PEER] == device
    config.write_text(json.dumps({PEER: mapping, "c" * 64: {**mapping, "account": "another"}}))
    with pytest.raises(ValueError, match="separate queues"):
        devices(config)


def test_empty_mapping_starts_but_admits_no_device(setup):
    root, _device, _ = setup
    config = root / "devices.json"
    config.write_text("{}")
    config.chmod(0o600)
    assert devices(config) == {}
    config.write_text("[]")
    with pytest.raises(ValueError, match="must be an object"):
        devices(config)


def test_pairing_requires_explicit_operator(setup):
    service = endpoint(setup)

    async def run():
        assert not await service.approve(PairingRequest("c" * 64, "unknown", 1))
        assert not await service.approve(PairingRequest(PEER, "synthetic", 0.01))
        task = asyncio.create_task(service.approve(PairingRequest(PEER, "synthetic", 2)))
        await asyncio.sleep(0)
        requests = await service.command("pairing.list")
        assert not task.done()
        await service.command("pairing.approve", requests[0]["request"])
        assert await task

    asyncio.run(run())


def test_context_wire_limit_independent_from_inflation(setup):
    root, device, request = setup
    # Legal gzip zero padding exercises the >16 MiB wire allowance without a zip bomb.
    request["context"] = store(root, CONTEXT + bytes(17 << 20), "large.jsonl.gz")
    assert asyncio.run(endpoint(setup).receive(PEER, request))["imported"] is True
    with pytest.raises(ValueError):
        RecordingIntake(device.root, context_max_bytes=MAX_CONTEXT_BYTES + 1)


def test_receipt_journal_failure_reuses_native_receipts(setup, monkeypatch):
    service = endpoint(setup)
    original = service.imports.connect
    calls = 0

    def fail_final_commit():
        nonlocal calls
        calls += 1
        if calls == 3:
            raise sqlite3.OperationalError("synthetic receipt write failure")
        return original()

    monkeypatch.setattr(service.imports, "connect", fail_final_commit)
    assert asyncio.run(service.receive(PEER, setup[2]))["error"] == "storage_error"
    records = jobs(setup[1].root)
    assert len(records) == 2
    assert service.imports.recent()[0]["imported"] is False
    assert asyncio.run(endpoint(setup).receive(PEER, setup[2]))["imported"] is True
    assert jobs(setup[1].root) == records


def test_remove_fences_and_drains_admitted_commit(setup, monkeypatch):
    service = endpoint(setup)
    entered, release = threading.Event(), threading.Event()
    original = service.imports.accept

    def wait(*args):
        entered.set()
        release.wait(10)
        return original(*args)

    monkeypatch.setattr(service.imports, "accept", wait)
    monkeypatch.setattr(service.server, "remove_peer", lambda _: True)

    async def run():
        importing = asyncio.create_task(service.receive(PEER, setup[2]))
        await asyncio.to_thread(entered.wait, 5)
        removing = asyncio.create_task(service.command("remove", PEER))
        await asyncio.sleep(0)
        assert not removing.done()
        assert (await service.receive(PEER, setup[2]))["error"] == "device_removed"
        release.set()
        assert (await importing)["error"] == "device_removed"
        assert (await removing)["removed"] is True
        assert not service.running
        assert len(jobs(setup[1].root)) == 2

    asyncio.run(run())


def test_exact_cutover_and_no_context(setup):
    root, device, request = setup
    device = replace(device, after=datetime.fromtimestamp(START // 1000, tz=UTC))
    receipt = Imports(root).accept(PEER, device, {**request, "context": None})
    assert set(receipt) == {"richVoice"}
    assert len(jobs(device.root)) == 1


def test_remove_invalidates_pending_pair_approval(setup, monkeypatch):
    service = endpoint(setup)
    monkeypatch.setattr(service.server, "remove_peer", lambda _: True)

    async def run():
        task = asyncio.create_task(service.approve(PairingRequest(PEER, "synthetic", 2)))
        await asyncio.sleep(0)
        pending = await service.command("pairing.list")
        await service.command("pairing.approve", pending[0]["request"])
        # Approval callback has not resumed yet. A subsequent removal must win.
        await service.command("remove", PEER)
        assert await task is False
        task = asyncio.create_task(service.approve(PairingRequest(PEER, "synthetic", 2)))
        await asyncio.sleep(0)
        pending = await service.command("pairing.list")
        await service.command("pairing.approve", pending[0]["request"])
        assert await task is True

    asyncio.run(run())
