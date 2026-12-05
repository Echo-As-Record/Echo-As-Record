"""Synthetic installer metadata tests. No service, socket, DB or actual user state."""

import importlib.util
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "provider_rebind", Path(__file__).with_name("rebind_provider_metadata.py")
)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@dataclass
class Assembly:
    rootfs: str
    launches: tuple = ()


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "OUT", tmp_path / "receipt/provider-wiring")
    monkeypatch.setattr(m, "BACK", tmp_path / "backup")
    old = Assembly("old", ("fixed-gateway-no-initialize",))
    new = Assembly("new")
    lane = tmp_path / "host/lanes/third"
    slot = tmp_path / "host/slot"
    slot.mkdir(parents=True)
    info = slot.stat()
    owner = {
        "version": 1,
        "slot_directory": str(slot),
        "device": info.st_dev,
        "inode": info.st_ino,
        "inventory": "old-fingerprint",
    }
    plan = {
        "subject": "third",
        "claim": "unchanged-test-claim",
        "fingerprint": "old-fingerprint",
        "storage_port": 12345,
    }

    def put(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(m.encode(value))
        path.chmod(0o600)

    put(tmp_path / "receipt/prepared.json", {"release": str(tmp_path / "new-release")})
    put(tmp_path / "host/inventory.json", {})
    put(tmp_path / "host/managed-runtime-owner.json", owner)
    put(slot / "slot.json", {"pending": None, "last": None})
    put(lane / "plan.json", plan)
    put(lane / "services.json", {"approved_base_urls": m.OLD, "dsn": "synthetic-only"})
    put(lane / "lane-launch.json", asdict(old))
    for name in ["gateway-intent.json", "gateway-start.intent.json", "gateway-ready.json"]:
        put(
            lane / name,
            {
                "version": 1,
                "subject": "third",
                "claim": plan["claim"],
                "assembly_sha256": m.sha(m.encode(asdict(old))),
            },
        )
    pending = [None]
    monkeypatch.setitem(
        sys.modules,
        "provision_accounts",
        SimpleNamespace(
            HostConfig=SimpleNamespace(
                model_validate=lambda _: SimpleNamespace(enabled=False, inventory=None)
            ),
            _mapped_fingerprint=lambda *_: "new-fingerprint",
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "octopus_mapped_launcher",
        SimpleNamespace(load_assembly=lambda p: old if p.name == "lane-launch.json" else new),
    )
    monkeypatch.setitem(
        sys.modules,
        "fair_slot",
        SimpleNamespace(FairSlot=lambda *_: SimpleNamespace(pending=lambda: pending[0])),
    )
    return tmp_path, owner, plan, pending


def test_rebind_preserves_owner_slot_and_plan_identity_in_canonical_bytes(state):
    root, owner, plan, _ = state
    slot = (root / "host/slot/slot.json").read_bytes()
    m.host()
    assert (root / "host/managed-runtime-owner.json").read_bytes() == m.encode(
        owner | {"inventory": "new-fingerprint"}
    )
    assert (root / "host/slot/slot.json").read_bytes() == slot
    assert json.loads((root / "host/lanes/third/plan.json").read_bytes()) == plan | {
        "fingerprint": "new-fingerprint"
    }
    assert (root / "backup/host/managed-runtime-owner.json").read_bytes() == m.encode(owner)


def test_pending_slot_refuses_rebind(state):
    root, owner, _, pending = state
    pending[0] = "synthetic-pending"
    with pytest.raises(AssertionError):
        m.host()
    assert (root / "host/managed-runtime-owner.json").read_bytes() == m.encode(owner)


def test_wrong_owner_identity_refuses_rebind(state):
    root, owner, _, _ = state
    owner["inode"] += 1
    path = root / "host/managed-runtime-owner.json"
    path.write_bytes(m.encode(owner))
    with pytest.raises(AssertionError):
        m.host()
    assert path.read_bytes() == m.encode(owner)
