"""Real owner-only bootstrap without a user, and pure transport/capacity fences."""

import os
import sqlite3
import sys
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from modules.core.api.tests.test_managed_only_multiuser import fresh_env as fresh_env
from modules.core.storage.tests import test_managed_account_flow as flow
from modules.core.storage.tests.conftest import postgres_server as postgres_server

DEPLOY = Path(__file__).resolve().parents[1] / "deploy/account-runtime"
sys.path.insert(0, str(DEPLOY))
try:
    import managed_directory_worker as directory_worker
    import managed_runtime
    import octopus_mapped_backend as mapped_backend
    from ear_api.upstream import GatewayError
    from managed_directory_client import ManagedDirectoryClient
    from mapped_lane_layout import LaneRequest, LayoutError, PublishRequest, run, verify_blank_files
    from standby_slot import StandbySlot
finally:
    sys.path.pop(0)


def test_only_one_unclaimed_lane_with_available_capacity(tmp_path):
    store = flow.AccountDirectory(tmp_path / "accounts.json")
    # Use a control root distinct from the API registry and directory.
    key = store.bootstrap(subject="owner").credential
    root = flow._dir(tmp_path / "roots")
    inv = SimpleNamespace(max_lanes=1, managed_runtime_resources_directory=root)
    manager = StandbySlot()
    manager.reserve(inv, store, Event())
    current = store.standby_slot()
    assert current is not None
    slot, phase = current
    assert phase == "building"
    assert manager.reserve(inv, store, Event()) == slot
    assert [r.subject for r in store.list_accounts(key)] == ["owner"]
    assert store.slot_offer(key) is None
    assert store.finish_initialization(slot, ready=True)
    assert store.runtime_status(slot) == ("active", "ready")
    assert slot not in dict((x[0], x[1:]) for x in store.runtime_snapshot())
    with store.runtime_admission(slot) as grant:
        assert grant is False
    assert not (root / "owner").exists()
    assert not list(root.iterdir())
    manager.next_check = 0
    root.joinpath(slot).mkdir(mode=0o700)
    assert store.offer_slot(slot, "a" * 64)
    assert store.claim_slot(key, slot, "a" * 64)
    # An old inventory's max_lanes=1 does not prevent a new, separate standby.
    replacement = manager.reserve(inv, store, Event())
    assert replacement is not None and replacement != slot
    assert manager.reserve(inv, store, Event()) == replacement
    assert store.slot_bindings() == {slot: "owner"}


def test_actual_directory_protocol_only_proof_and_binding_leave_worker(tmp_path):
    path = tmp_path / "accounts.json"
    d = flow.AccountDirectory(path)
    key = d.bootstrap(subject="owner").credential
    cli = ManagedDirectoryClient(
        (sys.executable, "-IB", str(DEPLOY / "managed_directory_worker.py"), str(path))
    )
    pending = d.create(key, subject="existing-request").credential
    assert d.request_initialization(pending) == "pending"
    # Represent an arrival after the host's cheap precheck but before its reserve RPC.
    assert cli.reserve_slot() is None and cli.standby_slot() is None
    assert cli.pending_initializations() == ("existing-request",)
    d.disable(key, subject="existing-request", expected_revision=1)
    p = cli.reserve_slot()
    assert p is not None and cli.standby_slot() == (p, "building")
    assert cli.pending_initializations() == (p,)
    assert cli.finish_initialization(p, ready=True)
    assert not any(r.subject == p for r in cli.snapshot())
    assert cli.slot_bindings() == {}
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    assert cli.offer_slot(p, "f" * 64, ttl_seconds=180, boot_id=boot)
    assert d.slot_offer(key) == (p, "f" * 64)
    assert cli.withdraw_slot_offer(p)
    assert d.slot_offer(key) is None


def test_blank_file_audit_rejects_spool_journal_and_profile(tmp_path):
    for sub in ("spool", "spool/blobs", "gateway", "model-profile", "extraction-state"):
        (tmp_path / sub).mkdir(mode=0o700)
    from ear_adapter.recording_intake import RecordingIntake

    RecordingIntake(tmp_path / "spool").arm_new_uploads()
    spool_db = tmp_path / "spool/intake.sqlite3"
    journal_db = tmp_path / "gateway/journal.sqlite3"
    with sqlite3.connect(journal_db) as c:
        c.execute("create table calls(i int)")
    journal_db.chmod(0o600)
    with sqlite3.connect(spool_db) as c:
        assert c.execute("PRAGMA user_version").fetchone() == (3,)
    verify_blank_files(tmp_path, mapped=False)
    for bad_version in (1, 4):
        with sqlite3.connect(spool_db) as c:
            c.execute(f"PRAGMA user_version={bad_version}")
        with pytest.raises(LayoutError):
            verify_blank_files(tmp_path, mapped=False)
        with sqlite3.connect(spool_db) as c:
            assert c.execute("PRAGMA user_version").fetchone() == (bad_version,)
    for valid_version in (2, 3):
        with sqlite3.connect(spool_db) as c:
            c.execute(f"PRAGMA user_version={valid_version}")
        verify_blank_files(tmp_path, mapped=False)
    for filename, table, insert in [
        (
            spool_db,
            "jobs",
            "insert into jobs (id,collection_channel_id,digest,size,kind,media,"
            "started_at,state) values ('one','test','digest',1,'audio','audio/wav','now','queued')",
        ),
        (
            spool_db,
            "source_bindings",
            "insert into source_bindings values ('test','phone','1','one')",
        ),
        (journal_db, "calls", "insert into calls values(1)"),
    ]:
        with sqlite3.connect(filename) as c:
            c.execute(insert)
        with pytest.raises(LayoutError):
            verify_blank_files(tmp_path, mapped=False)
        with sqlite3.connect(tmp_path / filename) as c:
            c.execute(f"delete from {table}")
    (tmp_path / "model-profile/profile.json").touch(mode=0o600)
    with pytest.raises(LayoutError):
        verify_blank_files(tmp_path, mapped=False)


@pytest.mark.postgres
@pytest.mark.nats
def test_stock_full_physical_slot_preexists_account(request, monkeypatch, tmp_path):
    if not all(os.getenv(k) == "1" for k in ("EAR_RUN_POSTGRES_TESTS", "EAR_RUN_NATS_TESTS")):
        pytest.skip("requires local disposable PG and JetStream")
    assert not any(
        os.getenv(k)
        for k in ("EAR_POSTGRES_TEST_DSN", "EAR_NATS_TEST_DSN", "DOCKER_HOST", "DOCKER_CONTEXT")
    )
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.syspath_prepend(str(DEPLOY))
    monkeypatch.setattr(flow, "_text", lambda _: "synthetic unused")
    image = flow.local._docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine")
    assert image.returncode == 0
    opts = conninfo_to_dict(request.getfixturevalue("postgres_server"))
    opts.pop("connect_timeout")
    dirfile = flow._dir(tmp_path / "directory") / "accounts.json"
    store = flow.AccountDirectory(dirfile)
    admin = store.bootstrap(subject="owner").credential
    registry, ctrl, policy, fair = [
        flow._dir(tmp_path / n) for n in ("registry", "resources", "policy", "slot")
    ]
    inv = flow.provision.HostInventory(
        account_directory_file=dirfile,
        managed_runtime_directory=registry,
        managed_runtime_resources_directory=ctrl,
        policy_root=policy,
        public_origin="http://127.0.0.1:18186",
        postgres_admin_dsn=SecretStr(make_conninfo("", **opts)),
        nats_image=image.stdout.strip(),
        approved_model_base_urls=("https://example.invalid/v1",),
        recording=flow.provision.Recording(
            adapter_version="ear-native/0.1.0+c32-fixture",
            launcher_argv=("/usr/bin/false",),
            ffmpeg_path="/usr/bin/false",
            ffprobe_path="/usr/bin/false",
        ),
    )
    flow.managed_dispatch.initialize_slot(inv, fair)
    with ExitStack() as stack:
        stack.callback(flow._remove_brokers, ctrl)
        services = flow.Services(stack)
        run = managed_runtime.Runtime(
            flow.provision.HostConfig(enabled=True, inventory=inv, standby_slot=True),
            fair,
            backend=flow.local.LocalLaneBackend(inv, services=services),
        )
        report = run.run(serve=False, stop=Event(), report=lambda _: None)
        assert report.provisioning.get("__standby__") == "offered", report
        offer = store.slot_offer(admin)
        assert offer is not None
        slot, proof = offer
        assert set(services.children) == {slot} and services.children[slot].poll() is None
        assert set(p.name for p in ctrl.iterdir()) == {slot}
        assert report.extraction == {} and slot not in report.prerequisites
        assert set(r.subject for r in store.list_accounts(admin)) == {"owner"}
        guest = store.create(admin, subject="newuser").credential
        assert store.claim_slot(guest, slot, proof)
        assert store.slot_binding("newuser") == (slot, proof)
        assert store.physical_subject("owner") == "owner"
        with store.runtime_admission(slot) as allowed:
            assert allowed
        store.disable(admin, subject="newuser", expected_revision=1)
        with store.runtime_admission(slot) as allowed:
            assert not allowed
        assert store.slot_offer(admin) is None


def test_mapped_publication_marks_only_anonymous_resource_prepared(fresh_env):
    import hashlib

    from ear_api.multiuser import MultiuserSettings

    store = fresh_env.directory
    slot = store.reserve_slot()
    req = LaneRequest(version=1, subject=slot, claim="c" * 24)
    config = MultiuserSettings.model_validate(fresh_env.config)
    assert run(config, "prepare", req) == "prepared"
    assert run(config, "verify", req) == "verified"
    publication = PublishRequest.model_validate(
        req.model_dump()
        | {
            "binding_token": "B" * 43,
            "storage_token": "S" * 43,
            "storage_port": 21011,
        }
    )
    assert run(config, "publish", publication) == "ready"
    assert store.standby_slot() == (slot, "prepared")
    assert store.slot_offer(fresh_env.admin) is None
    digest = hashlib.sha256(fresh_env.target(slot).read_bytes()).hexdigest()
    assert fresh_env.directory.offer_slot(slot, digest)
    account = store.create(fresh_env.admin, subject="logical").credential
    assert not store.claim_slot(account, slot, "1" * 64)
    assert store.claim_slot(account, slot, digest)
    assert not (fresh_env.resources / "logical").exists()
    assert not fresh_env.target("logical").exists()
    assert store.runtime_status(slot) == ("active", "ready")
    with store.runtime_admission(slot) as allowed:
        assert allowed
    assert set(r.subject for r in store.list_accounts(fresh_env.admin)) == {"operator", "logical"}


def test_saturated_private_snapshot_does_not_raise_public_limits(monkeypatch):
    rows = [[f"a{i:031}", "active", "uninitialized"] for i in range(256)]
    rows.append(["earslot_" + "a" * 24, "active", "pending"])
    response = {"v": 1, "op": "snapshot", "result": rows}
    raw = directory_worker.frame(response)
    assert 8192 < len(raw) <= directory_worker.REPLY_LIMIT
    code = "import sys;sys.stdin.buffer.read();sys.stdout.buffer.write(" + repr(raw) + ")"
    argv = (sys.executable, "-I", "-c", code)
    assert mapped_backend._helper_exchange(argv, b"query", directory_projection=True) == response
    with pytest.raises(flow.provision.UnknownOutcome):
        mapped_backend._helper_exchange(argv, b"query")
    client = ManagedDirectoryClient(argv)
    assert len(client.snapshot()) == 257
    monkeypatch.setattr(client, "_call", lambda *_: [*rows, rows[-1]])
    with pytest.raises(GatewayError):
        client.snapshot()


def test_resident_nonmapped_pool_rejected_before_touching_resources(tmp_path):
    runtime = managed_runtime.Runtime(
        Mock(standby_slot=True, enabled=True, inventory=object()), tmp_path
    )
    with pytest.raises(ValueError, match="resident standby slots require"):
        runtime.run(serve=True, stop=Event(), report=lambda _: None)
