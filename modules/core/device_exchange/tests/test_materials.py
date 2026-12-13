"""Ordinary portable device store, no SDK/network/real data."""

import base64
import hashlib
import json
import os
import sqlite3
from contextlib import closing
from io import BytesIO
from uuid import uuid4

import pytest
from ear_contracts.source_material import Material
from ear_device_exchange.materials import MaterialSource, account_inbox, arm_inbox, device_inbox
from ear_device_exchange.registry import Device, ExchangeError, Registry
from ear_materials import MaterialConflict, MaterialRejected, Policy, Route
from ear_materials.originals import OriginalRequest


@pytest.fixture
def root(tmp_path):
    for name in ("control", "materials", "state"):
        (tmp_path / name).mkdir(mode=0o700)
    cfg = tmp_path / "control/exchange.json"
    cfg.write_text(
        json.dumps(
            dict(
                state_dir="/state/data/devices/state",
                materials_root="/state/data/devices/materials",
                audio_target="speech",
                bind="127.0.0.1:0",
            )
        )
    )
    cfg.chmod(0o600)
    return tmp_path


def _pair(root, subject="alpha", *, prefix=""):
    registry = Registry(root / "state")
    device = Device(
        prefix + uuid4().hex, hashlib.sha256(subject.encode()).hexdigest(), subject, "fixture", 1
    )
    registry.activate(device)
    return registry, device


def _put(inbox, device, *, device_type="phone"):
    material = Material.model_validate(
        dict(
            kind="recording_audio",
            version=1,
            material_id=uuid4().hex,
            media_type="audio/mp4",
            captured_at="2026-01-01T00:00:00Z",
        )
    )
    source = device_type + ":" + device.device_id
    route = Route(source=source, kind=material.kind, versions=(1,), target="speech", max_bytes=256)
    return inbox.accept(source, material, BytesIO(b"synthetic"), Policy([route]))


def test_first_arm_before_pairing_does_not_skip_first_receipt(root):
    assert account_inbox(root, "alpha") is None and not list((root / "materials").iterdir())
    with arm_inbox(root, "alpha") as inbox:
        assert not (root / "state/devices.sqlite3").exists()
        with pytest.raises(BlockingIOError):
            device_inbox(root / "materials", "alpha")
        mark = inbox.high_watermark()
        assert mark == 0
    registry, device = _pair(root)
    writer = device_inbox(root / "materials", "alpha")
    receipt = _put(writer, device)
    registry.revoke("alpha", device.device_id, 2)
    reader = account_inbox(root, "alpha")
    assert reader is not None and reader.high_watermark() == 1
    seen = []
    assert (
        reader.deliver_once(
            "speech", lambda job, data: seen.append((job.id, data.read())), after=mark
        )
        == "dispatched"
    )
    assert seen == [(receipt.id, b"synthetic")]
    assert reader.deliver_once("speech", lambda *_: pytest.fail("duplicate")) == "idle"


@pytest.mark.parametrize("registered", [True, False])
def test_mixed_or_unknown_sources_rejected_even_on_cached_reader(root, registered):
    _, device = _pair(root)
    writer = device_inbox(root / "materials", "alpha")
    _put(writer, device)
    reader = account_inbox(root, "alpha")
    assert reader is not None
    wrong = (
        _pair(root, "beta")[1]
        if registered
        else Device(uuid4().hex, "e" * 64, "alpha", "fixture", 2)
    )
    _put(writer, wrong)
    with pytest.raises(ExchangeError):
        account_inbox(root, "alpha")
    with pytest.raises(ExchangeError):
        reader.deliver_once("speech", lambda *_: pytest.fail("leaked"))
    assert account_inbox(root, "beta") is None


@pytest.mark.parametrize("target", ["db", "registry", "folder", "control"])
def test_existing_reader_pins_files_and_directories(root, target):
    _, device = _pair(root)
    writer = device_inbox(root / "materials", "alpha")
    _put(writer, device)
    reader = account_inbox(root, "alpha")
    assert reader is not None
    path = {
        "db": writer.root / "materials.sqlite3",
        "registry": root / "state/devices.sqlite3",
        "folder": writer.root,
        "control": root / "control/exchange.json",
    }[target]
    old = path.with_name(path.name + ".old")
    path.rename(old)
    if target == "folder":
        path.mkdir(mode=0o700)
        (old / "materials.sqlite3").rename(path / "materials.sqlite3")
    else:
        path.write_bytes(old.read_bytes())
        path.chmod(0o600)
    with pytest.raises(ExchangeError):
        reader.high_watermark()


def test_orphaned_db_never_recreated_by_reader_or_writer(root):
    writer = device_inbox(root / "materials", "alpha")
    reader = account_inbox(root, "alpha")
    assert reader is not None
    path = writer.root / "materials.sqlite3"
    path.unlink()
    for action in (
        lambda: account_inbox(root, "alpha"),
        lambda: device_inbox(root / "materials", "alpha"),
        reader.high_watermark,
    ):
        with pytest.raises(FileNotFoundError):
            action()
        assert not path.exists()
    with pytest.raises(FileNotFoundError), arm_inbox(root, "alpha"):
        pytest.fail("recreated")
    assert not path.exists()


@pytest.mark.parametrize("override", ["manifest", "config", "tag"])
def test_purge_never_uses_ordinary_layout(root, override):
    if override == "manifest":
        (root / "state/purge-layout.json").touch(mode=0o600)
    elif override == "config":
        cfg = root / "control/exchange.json"
        cfg.write_text(json.dumps(json.loads(cfg.read_text()) | {"purge_generation": "e" * 64}))
    else:
        os.setxattr(root / "state", "user.ear-device-generation-v1", b"test")
    with pytest.raises(ExchangeError):
        account_inbox(root, "alpha")
    with pytest.raises(ExchangeError), arm_inbox(root, "alpha"):
        pytest.fail("purge allocated")
    assert not list((root / "materials").iterdir())


def test_old_schema_not_repaired(root):
    writer = device_inbox(root / "materials", "alpha")
    db_path = writer.root / "materials.sqlite3"
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("DROP TABLE material_remote_claims_v1")
    with pytest.raises(ExchangeError):
        account_inbox(root, "alpha")
    with pytest.raises(ExchangeError):
        device_inbox(root / "materials", "alpha").high_watermark()
    with closing(sqlite3.connect(db_path)) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_schema WHERE name='material_remote_claims_v1'"
        ).fetchall()


@pytest.mark.parametrize("prefix,device_type", [("", "phone"), ("desktop_", "desktop")])
def test_portable_originals_without_radio_or_module(root, prefix, device_type):
    source = MaterialSource(root)
    listing = OriginalRequest(op="list")
    assert source.originals("alpha", listing) == {"items": [], "next_before": None}
    assert not list((root / "materials").iterdir())
    registry, device = _pair(root, prefix=prefix)
    writer = device_inbox(root / "materials", "alpha")
    receipt = _put(writer, device, device_type=device_type)
    registry.revoke("alpha", device.device_id, 2)
    assert source.originals("alpha", listing)["items"][0]["id"] == receipt.id
    delete = OriginalRequest(op="delete", id=receipt.id)
    with pytest.raises(MaterialConflict):
        source.originals("alpha", delete)
    assert writer.deliver_once("speech", lambda *_: None) == "dispatched"
    chunk = OriginalRequest(op="chunk", id=receipt.id, offset=1, length=3)
    for operation in (chunk, delete):
        with pytest.raises(MaterialRejected):
            source.originals("beta", operation)
    assert base64.b64decode(source.originals("alpha", chunk)["data"]) == b"ynt"
    assert source.originals("alpha", delete) == {}
    with pytest.raises(MaterialRejected):
        source.originals("alpha", chunk)
    assert source.receipts("alpha", None)["items"][0]["state"] == "dispatched"
