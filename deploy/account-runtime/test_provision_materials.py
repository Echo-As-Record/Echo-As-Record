"""C32: real account reconciliation and embedded materials, no external services."""

from __future__ import annotations

import hashlib
import os
import secrets
import stat
import struct
import sys
import zlib
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, urlsplit

import pytest
from ear_api import interaction_paths
from ear_api.account_directory import AccountDirectory
from ear_contracts.source_material import Material
from ear_ingest.pairing import Pairing
from ear_materials import Delivery, MaterialConflict, MaterialRejected, MaterialUnavailable
from fastapi import HTTPException
from pydantic import SecretStr
from starlette.datastructures import Headers

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import provision_accounts as provision
    import provision_materials as materials
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux host provisioning")
TARGET = "image_fixture"
DEVICE = "synthetic-camera"
SOURCE = f"phone:{DEVICE}"
POLICY = {
    "targets": [{"id": TARGET, "accepts": {"image": [1]}}],
    "routes": [
        {"source": SOURCE, "kind": "image", "versions": [1], "target": TARGET, "max_bytes": 1024}
    ],
}
IMAGE = Material(
    kind="image",
    version=1,
    material_id="synthetic-frame-1",
    media_type="image/png",
    captured_at="2026-01-02T03:04:05Z",
)


def pixel(rgb: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00" + rgb))
        + chunk(b"IEND", b"")
    )


def inventory(tmp_path: Path, *, enabled: bool = True) -> provision.HostInventory:
    directory, published, resources, policy, installed = (
        provision.child_directory(tmp_path.resolve(), name)
        for name in ("directory", "published", "resources", "policy", "installed")
    )
    policy_file = installed / "materials.json"
    if enabled:
        provision.write_document(policy_file, POLICY)
    return provision.HostInventory(
        account_directory_file=directory / "accounts.json",
        managed_runtime_directory=published,
        managed_runtime_resources_directory=resources,
        policy_root=policy,
        public_origin="http://127.0.0.1:8787",
        postgres_admin_dsn=SecretStr("fixture-only"),
        nats_image="sha256:" + "a" * 64,
        approved_model_base_urls=("https://models.example.test/v1",),
        recording=provision.Recording(
            adapter_version="ear-native/0.1.0+fixture",
            launcher_argv=(sys.executable, "-I"),
            ffmpeg_path=sys.executable,
            ffprobe_path=sys.executable,
        ),
        materials_policy_file=policy_file if enabled else None,
    )


def pending(directory: AccountDirectory, admin: SecretStr, subject: str) -> None:
    credential = directory.create(admin, subject=subject).credential
    assert directory.request_initialization(credential) == "pending"


def enroll(lane: provision.Lane, device: str = DEVICE) -> Headers:
    # The provisioner prepared the store; the test issues only synthetic credentials.
    path = lane.root / "materials-pairing"
    assert (path / "devices.sqlite3").is_file()
    pairing = Pairing(path)
    code = parse_qs(urlsplit(pairing.invite("")).query)["code"][0]
    token = pairing.claim(code, device)
    assert token
    return Headers({"authorization": f"Bearer {token}", "x-device-id": device})


def reconcile(inv, directory, backend):
    return provision.reconcile_once(
        provision.HostConfig(enabled=True, inventory=inv), directory, backend
    )


def verified(_lane, check):
    check()
    return provision.VerifiedLane(secrets.token_urlsafe(32))


def load_lane(inv: provision.HostInventory, subject: str) -> provision.Lane:
    root = inv.managed_runtime_resources_directory / subject
    return provision.Lane(
        provision.Plan.model_validate(provision.read_document(root / "plan.json")), root
    )


def test_common_layout_onboards_and_dispatches_two_image_lanes(tmp_path):
    inv = inventory(tmp_path)
    directory = AccountDirectory(inv.account_directory_file)
    admin = directory.bootstrap(subject="operator").credential
    pending(directory, admin, "alpha")
    seen = {}

    def handle(scope: materials.MaterialScope, job: Delivery, stream: BinaryIO) -> None:
        assert job.source == SOURCE and job.target == TARGET and job.material == IMAGE
        output = inv.managed_runtime_resources_directory / scope.subject / "fixture-result.json"
        value = {"claim": scope.claim, "receipt": job.id, "pixel": stream.read().hex()}
        provision.write_document(output, value)  # Test-only durable, idempotent acknowledgment.
        seen[scope.subject] = value

    registration = materials.MaterialWorker(TARGET, handle)
    assert reconcile(inv, directory, verified) == {"alpha": "ready"}
    alpha = load_lane(inv, "alpha")
    alpha_auth = enroll(alpha)
    red = pixel(b"\xff\x00\x00")
    accept_a = materials.bind_materials_ingress(inv, alpha)
    work_a = materials.bind_materials_worker(inv, alpha, registration)
    assert accept_a and work_a
    a = accept_a(alpha_auth, IMAGE, BytesIO(red))
    assert a.state == "accepted" and not a.duplicate

    pending(directory, admin, "beta")
    before_ready: Headers | None = None

    def backend(lane, check):
        nonlocal before_ready
        # The real layout already ran, but the account is still pending and unpublished.
        auth = enroll(lane)
        accept = materials.bind_materials_ingress(inv, lane)
        dispatch = materials.bind_materials_worker(inv, lane, registration)
        assert accept and dispatch
        with pytest.raises(MaterialUnavailable, match="not admitting"):
            accept(auth, IMAGE, BytesIO(red))
        assert dispatch() == "not_admitted"
        before_ready = auth
        return verified(lane, check)

    assert reconcile(inv, directory, backend) == {"beta": "ready"}
    beta = load_lane(inv, "beta")
    beta_auth = before_ready
    blue = pixel(b"\x00\x00\xff")
    accept_b = materials.bind_materials_ingress(inv, beta)
    work_b = materials.bind_materials_worker(inv, beta, registration)
    assert accept_b and work_b and beta_auth
    assert work_b() == "idle" and not seen
    for accept, auth in ((accept_a, beta_auth), (accept_b, alpha_auth)):
        with pytest.raises(HTTPException) as rejected:
            accept(auth, IMAGE, BytesIO(red))
        assert rejected.value.status_code == 401
    with pytest.raises(MaterialRejected):
        accept_b(enroll(beta, "unlisted-camera"), IMAGE, BytesIO(blue))
    with pytest.raises(MaterialRejected):
        accept_b(beta_auth, IMAGE.model_copy(update={"version": 2}), BytesIO(blue))
    b = accept_b(beta_auth, IMAGE, BytesIO(blue))
    assert b.state == "accepted" and not b.duplicate and a.id != b.id
    with pytest.raises(MaterialConflict):
        accept_a(alpha_auth, IMAGE, BytesIO(blue))

    assert work_b() == "dispatched" and set(seen) == {"beta"}
    assert work_a() == "dispatched" and set(seen) == {"alpha", "beta"}
    assert alpha.plan.claim != beta.plan.claim
    for lane, receipt, data, auth, accept, work in (
        (alpha, a, red, alpha_auth, accept_a, work_a),
        (beta, b, blue, beta_auth, accept_b, work_b),
    ):
        assert seen[lane.plan.subject] == {
            "claim": lane.plan.claim,
            "receipt": receipt.id,
            "pixel": data.hex(),
        }
        worker_path = lane.root / "materials-worker.json"
        runtime_path = lane.root / "materials-runtime.json"
        inbox, pairing = lane.root / "materials", lane.root / "materials-pairing"
        for path in (
            worker_path,
            runtime_path,
            inbox / "materials.sqlite3",
            pairing / "devices.sqlite3",
        ):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        for path in (inbox, pairing):
            assert stat.S_IMODE(path.stat().st_mode) == 0o700
        worker, runtime = (
            provision.read_document(worker_path),
            provision.read_document(runtime_path),
        )
        assert worker is not None and worker == {
            "version": 1,
            "subject": lane.plan.subject,
            "claim": lane.plan.claim,
            "inbox_root": str(lane.root / "materials"),
        }
        assert runtime == worker | {
            "policy_file": str(inv.materials_policy_file),
            "pairing_root": str(lane.root / "materials-pairing"),
        }
        public = provision.read_document(
            inv.managed_runtime_directory / f"{lane.plan.subject}.json"
        )
        assert public and public.keys() == {"version", "account", "model_profile_file"}
        assert public["account"]["recording_intake_root"] == str(lane.root / "spool")
        assert (
            not {"inbox_root", "materials_policy_file", "pairing_root"} & public["account"].keys()
        )
        assert work() == "idle"
        replay = accept(auth, IMAGE, BytesIO(data))
        assert (replay.id, replay.state, replay.duplicate) == (receipt.id, "dispatched", True)
    assert not (alpha.root / "materials").samefile(beta.root / "materials")

    actor = directory.read_account(admin, subject="beta")
    directory.disable(admin, subject="beta", expected_revision=actor.revision)
    with pytest.raises(MaterialUnavailable, match="not admitting"):
        accept_b(beta_auth, IMAGE, BytesIO(blue))
    assert work_b() == "not_admitted"
    assert work_a() == "idle"


def test_materials_off_retains_old_fingerprint_and_creates_no_bindings(tmp_path):
    inv = inventory(tmp_path, enabled=False)
    payload = inv.model_dump_json(exclude={"materials_policy_file"}).encode()
    expected = hashlib.sha256(payload + b"\0fixture-only").hexdigest()
    assert inv.fingerprint() == expected
    directory = AccountDirectory(inv.account_directory_file)
    admin = directory.bootstrap(subject="operator").credential
    pending(directory, admin, "alpha")
    assert reconcile(inv, directory, verified) == {"alpha": "ready"}
    lane = load_lane(inv, "alpha")
    assert not list(lane.root.glob("materials*"))
    assert materials.bind_materials_ingress(inv, lane) is None
    assert (
        materials.bind_materials_worker(
            inv, lane, materials.MaterialWorker(TARGET, lambda *_: None)
        )
        is None
    )


@pytest.mark.parametrize("alias", ["symlink", "hardlink", "under_lane_resources"])
def test_inventory_refuses_policy_aliases(tmp_path, alias):
    inv = inventory(tmp_path)
    policy = inv.materials_policy_file
    assert policy is not None
    path = policy.with_name("other.json")
    if alias == "symlink":
        path.symlink_to(policy)
    elif alias == "hardlink":
        path.hardlink_to(policy)
    else:
        path = inv.managed_runtime_resources_directory / "other.json"
        provision.write_document(path, POLICY)
    with pytest.raises(ValueError):
        inv.model_copy(update={"materials_policy_file": path}).check_paths()


@pytest.mark.parametrize(
    "alias", ["symlink_dir", "hardlink_db", "symlink_sidecar", "copied_binding", "nested_mount"]
)
def test_runtime_rejects_cross_lane_aliases(tmp_path, alias, monkeypatch):
    inv = inventory(tmp_path)
    directory = AccountDirectory(inv.account_directory_file)
    admin = directory.bootstrap(subject="operator").credential
    pending(directory, admin, "alpha")
    pending(directory, admin, "beta")
    assert reconcile(inv, directory, verified) == {"alpha": "ready", "beta": "ready"}
    alpha, beta = (load_lane(inv, subject) for subject in ("alpha", "beta"))
    a_root, b_root = alpha.root / "materials", beta.root / "materials"
    register = materials.MaterialWorker(TARGET, lambda *_: pytest.fail("unsafe dispatch"))
    work = materials.bind_materials_worker(inv, beta, register)
    accept = materials.bind_materials_ingress(inv, beta)
    assert work and accept
    auth = enroll(beta)
    if alias == "symlink_dir":
        b_root.rename(b_root.with_name("materials-retained"))
        b_root.symlink_to(a_root, target_is_directory=True)
    elif alias == "hardlink_db":
        db = b_root / "materials.sqlite3"
        db.unlink()
        os.link(a_root / db.name, db)
    elif alias == "symlink_sidecar":
        (b_root / "materials.sqlite3-wal").symlink_to(a_root / "materials.sqlite3")
    elif alias == "copied_binding":
        for name in ("materials-worker.json", "materials-runtime.json"):
            (beta.root / name).write_bytes((alpha.root / name).read_bytes())
    else:
        # Exercise the Linux mount topology check without privileged mounts.
        mounts = interaction_paths._mounts()
        mounts[-1] = interaction_paths._Mount("fixture", a_root, b_root)
        monkeypatch.setattr(interaction_paths, "_mounts", lambda: mounts)
    with pytest.raises((ValueError, MaterialUnavailable)):
        work()
    with pytest.raises((ValueError, MaterialUnavailable)):
        accept(auth, IMAGE, BytesIO(b"unused"))


def test_ingress_refuses_an_aliased_pairing_database(tmp_path):
    inv = inventory(tmp_path)
    directory = AccountDirectory(inv.account_directory_file)
    admin = directory.bootstrap(subject="operator").credential
    pending(directory, admin, "alpha")
    pending(directory, admin, "beta")
    assert reconcile(inv, directory, verified) == {"alpha": "ready", "beta": "ready"}
    alpha, beta = (load_lane(inv, subject) for subject in ("alpha", "beta"))
    auth = enroll(alpha)
    accept = materials.bind_materials_ingress(inv, beta)
    assert accept
    a_db, b_db = (lane.root / "materials-pairing" / "devices.sqlite3" for lane in (alpha, beta))
    b_db.unlink()
    b_db.symlink_to(a_db)
    with pytest.raises(MaterialUnavailable, match="unsafe materials store"):
        accept(auth, IMAGE, BytesIO(b"not admitted"))


def test_invalid_installed_policy_cannot_publish_a_lane(tmp_path):
    inv = inventory(tmp_path)
    policy = inv.materials_policy_file
    assert policy is not None
    policy.write_text('{"targets":[], "routes": [{"kind":"image"}]}')
    directory = AccountDirectory(inv.account_directory_file)
    admin = directory.bootstrap(subject="operator").credential
    pending(directory, admin, "alpha")
    assert reconcile(inv, directory, lambda *_: pytest.fail("unexpected backend")) == {
        "alpha": "retry"
    }
    assert not list(inv.managed_runtime_directory.iterdir())
    assert not list(load_lane(inv, "alpha").root.glob("materials*"))


@pytest.mark.parametrize(
    "store", ["materials/materials.sqlite3", "materials-pairing/devices.sqlite3"]
)
def test_provision_retry_does_not_recreate_a_missing_bound_store(tmp_path, store):
    inv = inventory(tmp_path)
    directory = AccountDirectory(inv.account_directory_file)
    admin = directory.bootstrap(subject="operator").credential
    pending(directory, admin, "alpha")

    def fail(_lane, _check):
        raise RuntimeError("retry after common layout")

    assert reconcile(inv, directory, fail) == {"alpha": "retry"}
    lane = load_lane(inv, "alpha")
    path = lane.root / store
    before = path.stat().st_ino
    assert reconcile(inv, directory, fail) == {"alpha": "retry"}
    assert path.stat().st_ino == before and load_lane(inv, "alpha") == lane
    path.unlink()
    assert reconcile(inv, directory, verified) == {"alpha": "unknown"}
    assert not path.exists() and directory.runtime_status("alpha") == ("active", "pending")
