"""Managed host-loop fences and opt-in disposable lane recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import psycopg
import pytest
from ear_storage_client import AppendRaw, Context
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_raw
from nats.aio.client import Client
from nats.js.errors import NotFoundError
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import managed_runtime as runtime
    from managed_dispatch import initialize_slot
    from test_provision_accounts import (
        _accounts,
        config,
        local,
        postgres_server,  # noqa: F401
        provision,
    )
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux managed host runtime")


def _slot(tmp_path, inv):
    path = tmp_path / "slot"
    path.mkdir(mode=0o700)
    initialize_slot(inv, path)
    return path


def _disable(directory, admin, subject):
    record = directory.read_account(admin, subject=subject)
    directory.disable(admin, subject=subject, expected_revision=record.revision)


@pytest.mark.parametrize("serve", [False, True])
def test_disabled_runtime_does_not_access_host(tmp_path, monkeypatch, serve):
    cfg = config(tmp_path).model_copy(update={"enabled": False})
    unexpected = Mock(side_effect=AssertionError("disabled runtime accessed host state"))
    monkeypatch.setattr(provision.HostInventory, "check_paths", unexpected)
    for name in ("AccountDirectory", "_owner", "_slot", "LocalLaneBackend", "reconcile_once"):
        monkeypatch.setattr(runtime, name, unexpected)
    reports = []
    result = runtime.Runtime(cfg, tmp_path / "absent").run(
        serve=serve, stop=Event(), report=reports.append
    )
    assert reports == [result] == [runtime.Report("disabled")]
    unexpected.assert_not_called()
    assert not (tmp_path / "absent").exists()
    inv = cfg.inventory
    assert inv is not None
    assert not list(inv.account_directory_file.parent.iterdir())


def test_owner_covers_different_slot_and_is_released(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    inv = cfg.inventory
    assert inv is not None
    directory, admin = _accounts(inv)
    for subject in ("alpha", "beta"):
        _disable(directory, admin, subject)
    slot = _slot(tmp_path, inv)
    other_slot = tmp_path / "different-uninitialized-slot"
    contender = runtime.Runtime(cfg, other_slot)
    slot_probe = Mock(wraps=runtime._slot)
    monkeypatch.setattr(runtime, "_slot", slot_probe)
    report = Mock()

    def while_owner_held(result):
        assert result.status == "done"
        with pytest.raises(runtime.OwnerBusy):
            contender.run(serve=False, stop=Event(), report=report)

    backend = Mock(side_effect=AssertionError("disabled subject provisioned"))
    host = runtime.Runtime(cfg, slot, backend=backend)
    host.run(serve=False, stop=Event(), report=while_owner_held)
    slot_probe.assert_called_once_with(inv, slot)
    report.assert_not_called()
    assert not other_slot.exists()
    assert host.run(serve=False, stop=Event(), report=report).status == "done"
    backend.assert_not_called()


def test_run_defers_retry_and_blocks_unknown_only_if_still_pending(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    inv = cfg.inventory
    assert inv is not None
    directory, admin = _accounts(inv)
    gamma = directory.create(admin, subject="gamma").credential
    assert directory.request_initialization(gamma) == "pending"
    slot = _slot(tmp_path, inv)
    attempts = []
    plans = {}
    clock = [10.0]
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])
    tick = Mock(side_effect=AssertionError("non-ready lane extracted"))
    monkeypatch.setattr(runtime.mvp_worker, "run_extraction_tick", tick)

    class Backend(local.LocalLaneBackend):
        def __call__(
            self, lane: provision.Lane, check: Callable[[], None]
        ) -> provision.VerifiedLane:
            subject = lane.plan.subject
            check()
            attempts.append(subject)
            if subject == "gamma":
                _disable(directory, admin, subject)
                raise provision.UnknownOutcome("uncertain after disable")
            if subject == "beta":
                raise provision.UnknownOutcome("active request with ambiguous work")
            if subject not in plans:
                plans[subject] = lane.plan
                raise OSError("transient")
            assert lane.plan == plans[subject]
            _disable(directory, admin, subject)
            check()
            pytest.fail("disabled retry passed its lifecycle recheck")

        def resume(self, lane: provision.Lane, check: Callable[[], None]) -> provision.VerifiedLane:
            pytest.fail("non-ready lane resumed")

    class Stop(Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert directory.runtime_status("beta") == ("active", "blocked")
            assert directory.runtime_status("gamma") == ("disabled", "pending")
            if clock[0] == 10.0:
                assert attempts == ["alpha", "beta", "gamma"]
                clock[0] += runtime._RETRY - 1
            elif clock[0] == 10.0 + runtime._RETRY - 1:
                assert attempts == ["alpha", "beta", "gamma"]
                clock[0] += 1
            else:
                self.set()
            return self.is_set()

    reports = []
    result = runtime.Runtime(cfg, slot, backend=Backend(inv)).run(
        serve=True, stop=Stop(), report=reports.append
    )
    assert attempts == ["alpha", "beta", "gamma", "alpha"]
    assert reports[0].provisioning == {"alpha": "retry", "beta": "unknown", "gamma": "unknown"}
    assert reports[1].provisioning == {"alpha": "retry"}
    assert reports[2].provisioning == {"alpha": "stopped"}
    assert all(r.recording == "no_enabled_lane" and not r.extraction for r in reports[:-1])
    assert result == reports[-1] == runtime.Report("stopped")
    assert directory.runtime_status("alpha") == ("disabled", "pending")
    assert not list(inv.managed_runtime_directory.iterdir())
    tick.assert_not_called()


def test_unmapped_dispatch_validates_current_projection_binding(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    inv = cfg.inventory
    assert inv is not None
    root = provision.child_directory(inv.managed_runtime_resources_directory, "alpha")
    projection = runtime.recording_slot.RuntimeLane(root, inv.policy_root, "alpha")
    native = SimpleNamespace(
        storage_url="http://127.0.0.1:19001",
        storage_token="synthetic",
        version=inv.recording.adapter_version,
        command=inv.recording.launcher_argv,
        ffmpeg=inv.recording.ffmpeg_path,
        ffprobe=inv.recording.ffprobe_path,
        offline_sockets=None,
    )
    entry = SimpleNamespace(
        lane=SimpleNamespace(plan=SimpleNamespace(storage_url=native.storage_url)),
        tokens=(None, native.storage_token),
        config=None,
    )

    def dispatch(_, *, validate_lane, **_kw):
        validate_lane("alpha", projection, native)
        return runtime.recording_slot.Result("no_enabled_lane")

    monkeypatch.setattr(runtime.recording_slot, "dispatch", dispatch)
    monkeypatch.setattr(runtime.mvp_worker, "run_extraction_tick", lambda *_, **_kw: False)
    runner = runtime.Runtime(cfg, tmp_path / "slot")
    directory = SimpleNamespace(runtime_admission=Mock())
    args = (inv, directory, {"alpha": entry}, Event())
    assert runner._dispatch(*args)[0].status == "no_enabled_lane"
    native.storage_token = "wrong"
    assert runner._dispatch(*args)[0].status == "unavailable"


def test_ready_lane_disabled_after_resume_is_not_dispatched(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    inv = cfg.inventory
    assert inv is not None
    directory, admin = _accounts(inv)
    _disable(directory, admin, "beta")
    assert directory.finish_initialization("alpha", ready=True)
    slot = _slot(tmp_path, inv)
    root = provision.child_directory(inv.managed_runtime_resources_directory, "alpha")
    plan = provision._plan(root / "plan.json", "alpha", inv)
    proof = provision.VerifiedLane("fixture-token")
    settings = runtime.mvp_worker.Settings(
        module="extraction",
        storage_url=plan.storage_url,
        storage_token=SecretStr("x" * 43),
        consumer=runtime.CONSUMER,
        journal_namespace=plan.subject,
        state_dir=str(root / "extraction-state"),
        gateway_url=plan.gateway_url,
        model="default",
    )
    entry = runtime._Work(provision.Lane(plan, root), settings, (proof.storage_token,), ())
    monkeypatch.setattr(runtime, "_work", lambda *_: entry)
    monkeypatch.setattr(runtime, "_receipt_stats", lambda *_: ())

    def resume(lane, check):
        assert lane == entry.lane
        check()
        _disable(directory, admin, "alpha")
        return proof  # Retirement after the last backend check.

    backend = Mock()
    backend.resume.side_effect = resume
    tick = Mock(side_effect=AssertionError("disabled ready lane extracted"))
    recording = Mock(wraps=runtime.recording_slot.dispatch)
    monkeypatch.setattr(runtime.mvp_worker, "run_extraction_tick", tick)
    monkeypatch.setattr(runtime.recording_slot, "dispatch", recording)
    host = runtime.Runtime(cfg, slot, backend=backend)
    first = host.run(serve=False, stop=Event(), report=lambda _: None)
    second = host.run(serve=False, stop=Event(), report=lambda _: None)
    assert first.prerequisites == {"alpha": "stopped"}
    assert second.prerequisites == {}
    assert all(r.recording == "no_enabled_lane" and not r.extraction for r in (first, second))
    assert [call.kwargs["candidates"] for call in recording.call_args_list] == [(), ()]
    backend.resume.assert_called_once()
    backend.assert_not_called()
    tick.assert_not_called()


def _once(cfg_path, slot, expected, *, exit_code=0):
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(HERE / "managed_runtime.py"),
            "--config",
            str(cfg_path),
            "--slot-directory",
            str(slot),
            "--once",
        ],
        timeout=25,
        capture_output=True,
        check=False,
    )
    assert result.returncode == exit_code, json.loads(result.stdout or b"null")
    assert not result.stderr
    assert json.loads(result.stdout) == asdict(expected)


def _receipt_string(path: Path, key: str) -> str:
    document = provision.read_document(path)
    assert document is not None, f"missing {path.name}"
    value = document[key]
    if not isinstance(value, str):
        pytest.fail(f"{path.name}: {key} must be a string", pytrace=False)
    return value


def _lane_snapshot(lane, inv):
    root = lane.root
    receipts = (
        "plan.json",
        "database.json",
        "postgres-cluster.json",
        "broker.json",
        "services.json",
        "managed-notes-rule.json",
        "intake.json",
        "nats/server.conf",
        "extraction-state/identity.json",
    )
    pinned = [
        *(root.glob("identities/*.json")),
        *(root / name for name in receipts),
        inv.managed_runtime_directory / f"{lane.plan.subject}.json",
    ]
    fixed = {p: (p.stat().st_ino, hashlib.sha256(p.read_bytes()).digest()) for p in pinned}
    stores = ("nats/data", "gateway/journal.sqlite3", "spool/intake.sqlite3")
    on_disk = tuple((root / name).stat().st_ino for name in stores)
    with psycopg.connect(_receipt_string(root / "services.json", "dsn")) as conn:
        principals = conn.execute("SELECT * FROM storage.principals ORDER BY id").fetchall()
        assert len(principals) == 4
        consumer = conn.execute(
            "SELECT generation, config_text FROM storage.consumers "
            "WHERE name=%s AND ready AND enabled",
            (runtime.CONSUMER,),
        ).fetchone()
        assert consumer is not None
    with psycopg.connect(local.admin_dsn(inv)) as conn:
        claims = conn.execute(
            "SELECT d.oid, r.oid, r.rolpassword FROM pg_database d "
            "JOIN pg_authid r ON r.oid=d.datdba WHERE d.datname=%s",
            (lane.plan.name,),
        ).fetchone()
        assert claims is not None
    db = hashlib.sha256(repr((claims, principals, consumer)).encode()).digest()
    return (fixed, on_disk, db), consumer[0]


async def _jetstream(lane, durable, *, feedback_id=None, delete=False):
    cfg = local.relay_config(lane)
    client = Client()
    try:
        async with asyncio.timeout(6):
            await client.connect(
                servers=list(cfg.servers), token=cfg.token, connect_timeout=2, allow_reconnect=False
            )
            js = client.jetstream(timeout=2)
            if delete:
                assert await js.delete_consumer(cfg.stream, durable)
                return None
            consumer = await js.consumer_info(cfg.stream, durable)
            info = await js.stream_info(cfg.stream)
            # Persist a nonzero acknowledged cursor, not consumer.created: the
            # latter can be reconstructed with a different timestamp on restart.
            msg = await js.get_last_msg(cfg.stream, cfg.prefix + ".data_changed.feedback.api")
            data, ack_floor = msg.data, consumer.ack_floor
            assert data is not None and ack_floor is not None
            assert json.loads(data)["data_id"] == feedback_id
            assert ack_floor.consumer_seq > 0
            assert ack_floor.stream_seq == msg.seq
            return (
                info.created,
                ack_floor.consumer_seq,
                ack_floor.stream_seq,
                hashlib.sha256(data).digest(),
            )
    finally:
        await client.close()


@pytest.mark.postgres
@pytest.mark.nats
def test_cli_repairs_stopped_ready_lane_without_recreating_credentials_or_state(tmp_path, request):
    if os.environ.get("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_NATS_TESTS=1 (isolated Docker)")
    if os.environ.get("EAR_RUN_POSTGRES_TESTS") != "1" or any(
        os.environ.get(key) for key in ("EAR_NATS_TEST_DSN", "EAR_POSTGRES_TEST_DSN")
    ):
        pytest.fail("requires disposable PostgreSQL and NATS")
    fixture_dsn = request.getfixturevalue("postgres_server")
    if not isinstance(fixture_dsn, str):
        pytest.fail("postgres_server must provide a DSN string", pytrace=False)
    options = conninfo_to_dict(fixture_dsn)
    options.pop("connect_timeout")
    image = local._docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine")
    assert image.returncode == 0
    cfg = config(tmp_path, dsn=make_conninfo("", **options), image=image.stdout.strip())
    inv = cfg.inventory
    assert inv is not None
    directory, admin = _accounts(inv)
    _disable(directory, admin, "beta")
    slot = _slot(tmp_path, inv)
    cfg_path = provision.child_directory(tmp_path, "cfg") / "runtime.json"
    document = cfg.model_dump(mode="json")
    document["inventory"]["postgres_admin_dsn"] = inv.postgres_admin_dsn.get_secret_value()
    provision.write_document(cfg_path, document)
    root = inv.managed_runtime_resources_directory / "alpha"
    plan_file = root / "plan.json"
    systemctl = ["/usr/bin/systemctl", "--user"]

    def read_lane():
        plan = provision.Plan.model_validate(provision.read_document(plan_file))
        return provision.Lane(plan, root)

    def owned_container(lane):
        container = local._inspect(lane.plan.name + "_nats")
        if container is not None:
            assert container["Config"]["Labels"][local._LABEL] == lane.plan.claim
        return container

    errors = []
    backend = local.LocalLaneBackend(inv)

    def provision_with_diagnostics(lane, check):
        try:
            return backend(lane, check)
        except Exception as exc:
            frame = exc.__traceback__
            assert frame is not None
            while (next_frame := frame.tb_next) is not None:
                frame = next_frame
            errors.append(
                (type(exc).__name__, Path(frame.tb_frame.f_code.co_filename).name, frame.tb_lineno)
            )
            raise

    try:
        assert provision.reconcile_once(cfg, directory, provision_with_diagnostics) == {
            "alpha": "ready"
        }, errors
        assert directory.runtime_status("alpha") == ("active", "ready")
        lane = read_lane()
        # Use the real Storage writer and relay to advance the existing
        # extraction durable. Other-module feedback is ACKed without model work.
        feedback = make_raw(
            "feedback",
            {"module": "recording_attribution", "command": {}},
            start="2026-11-05T00:00:00Z",
        )
        api_token = _receipt_string(root / "identities/api_user.json", "token")
        with RemoteStorageClient(api_token, lane.plan.storage_url) as storage:
            (event,) = (
                storage.write([AppendRaw(feedback)], Context.feedback(feedback.id)).check().events
            )
        dsn = _receipt_string(root / "services.json", "dsn")
        with psycopg.connect(dsn, autocommit=True) as conn:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                relayed = conn.execute(
                    "SELECT delivered_at IS NOT NULL FROM storage.outbox WHERE event_id=%s",
                    (event.event_id,),
                ).fetchone()
                if relayed == (True,):
                    break
                time.sleep(0.05)
            else:
                pytest.fail("disposable lane did not relay the synthetic feedback")
        steady = runtime.Report(
            "done",
            prerequisites={"alpha": "verified"},
            recording="no_enabled_lane",
            extraction={"alpha": "tick"},
        )
        _once(cfg_path, slot, steady)
        before, durable = _lane_snapshot(lane, inv)
        broker_before = asyncio.run(_jetstream(lane, durable, feedback_id=feedback.id))
        container = owned_container(lane)
        assert container is not None and container["State"]["Running"]
        container_id = container["Id"]
        unit = local.SystemdServices.unit(lane)
        assert local._command([*systemctl, "stop", unit]).returncode == 0
        assert local._command([*systemctl, "is-active", unit]).returncode != 0
        assert local._docker("stop", "--time", "3", container_id).returncode == 0
        stopped = owned_container(lane)
        assert stopped is not None and not stopped["State"]["Running"]

        _once(cfg_path, slot, steady)
        assert local._command([*systemctl, "is-active", unit]).returncode == 0
        repaired = owned_container(lane)
        assert repaired is not None
        assert repaired["Id"] == container_id and repaired["State"]["Running"]
        assert _lane_snapshot(lane, inv) == (before, durable)
        assert asyncio.run(_jetstream(lane, durable, feedback_id=feedback.id)) == broker_before

        asyncio.run(_jetstream(lane, durable, delete=True))
        _once(
            cfg_path,
            slot,
            runtime.Report(
                "degraded", prerequisites={"alpha": "unverified"}, recording="no_enabled_lane"
            ),
            exit_code=1,
        )
        assert _lane_snapshot(lane, inv) == (before, durable)
        assert directory.runtime_status("alpha") == ("active", "ready")
        with pytest.raises(NotFoundError):
            asyncio.run(_jetstream(lane, durable))
    finally:
        if plan_file.is_file():
            lane = read_lane()
            try:
                local._command([*systemctl, "stop", local.SystemdServices.unit(lane)])
            finally:
                container = owned_container(lane)
                if container is not None:
                    assert local._docker("rm", "--force", container["Id"]).returncode == 0
