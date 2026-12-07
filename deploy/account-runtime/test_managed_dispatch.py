"""Synthetic Linux integration for bounded C32 worker admission (no DB or provider)."""

from __future__ import annotations

import io
import json
import secrets
import subprocess
import sys
import wave
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.module_manifests import discover_installed_modules
from ear_contracts import SystemRecord, new_id
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import managed_dispatch as managed
    import provision_accounts as provision
    import recording_slot
    from fair_slot import Binding, Readiness, Snapshot
finally:
    sys.path.pop(0)

worker = managed.mvp_worker
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux host dispatch")


class Fixture:
    def __init__(self, tmp_path):
        self.root = tmp_path
        for name in ("identities", "published", "resources", "policy", "slot", "config"):
            (tmp_path / name).mkdir(mode=0o700)
        self.inventory = provision.HostInventory(
            account_directory_file=tmp_path / "identities" / "accounts.json",
            managed_runtime_directory=tmp_path / "published",
            managed_runtime_resources_directory=tmp_path / "resources",
            policy_root=tmp_path / "policy",
            public_origin="http://127.0.0.1:8787",
            postgres_admin_dsn=SecretStr("not used by dispatch"),
            nats_image="sha256:" + "a" * 64,
            approved_model_base_urls=("https://models.example.test/v1",),
            recording=provision.Recording(
                adapter_version="ear-native/0.1.0+fixture",
                launcher_argv=("/usr/bin/false",),
                ffmpeg_path="/usr/bin/false",
                ffprobe_path="/usr/bin/false",
            ),
        )
        self.cfg = provision.HostConfig(enabled=True, inventory=self.inventory)
        self.slot = tmp_path / "slot"
        self.directory = AccountDirectory(self.inventory.account_directory_file)
        self.admin = self.directory.bootstrap(subject="operator").credential
        self.lanes = {}
        self.tokens = {}
        managed.initialize_slot(self.inventory, self.slot)

    def request(self, subject):
        issued = self.directory.create(self.admin, subject=subject)
        assert self.directory.request_initialization(issued.credential) == "pending"

    def backend(self, lane, check):
        check()
        self.lanes[lane.plan.subject] = lane
        ids = self.tokens[lane.plan.subject] = {
            key: secrets.token_urlsafe(32) for key in ("api_user", "recording", "extraction")
        }
        root = lane.root
        identities = provision.child_directory(root, "identities")
        for role, token in ids.items():
            provision.write_document(identities / f"{role}.json", {"id": new_id(), "token": token})
            provision.write_document(
                identities / f"{role}.intent.json",
                {"version": 1, "claim": lane.plan.claim, "identity": role},
            )
        fixed = self.inventory.recording
        provision.write_document(
            root / "recording.json",
            {
                "spool_root": str(root / "spool"),
                "scratch_dir": str(root / "scratch"),
                "module_state_dir": str(root / "worker-policy"),
                "offline_isolated": True,
                "adapter_version": fixed.adapter_version,
                "launcher_argv": list(fixed.launcher_argv),
                "ffmpeg_path": fixed.ffmpeg_path,
                "ffprobe_path": fixed.ffprobe_path,
                "storage_url": lane.plan.storage_url,
                "storage_token": ids["recording"],
            },
        )
        provision.write_document(
            root / "extraction.json",
            {
                "module": "extraction",
                "storage_url": lane.plan.storage_url,
                "storage_token": ids["extraction"],
                "consumer": "extraction.jobs",
                "journal_namespace": lane.plan.subject,
                "state_dir": str(root / "extraction-state"),
                "gateway_url": lane.plan.gateway_url,
                "model": "default",
                "managed_recording_notes": {
                    "rule_id": new_id(),
                    "adapter_version": fixed.adapter_version,
                },
                "max_jobs_per_tick": 2,
            },
        )
        return provision.VerifiedLane(ids["api_user"])

    def provision(self):
        return provision.reconcile_once(self.cfg, self.directory, self.backend)

    def toggle_recording(self, subject):
        AccountModuleControls(
            self.inventory.policy_root, subject, discover_installed_modules()
        ).update(
            "recording_upload", ModulePreference(enabled=True, expected_revision=1), operator=False
        )

    def disable(self, subject):
        row = self.directory.read_account(self.admin, subject=subject)
        self.directory.disable(self.admin, subject=subject, expected_revision=row.revision)

    def remove(self, subject):
        row = self.directory.read_account(self.admin, subject=subject)
        self.directory.remove(self.admin, subject=subject, expected_revision=row.revision)

    def dispatch(self, *, stop=None):
        return managed.dispatch_once(self.cfg, slot_directory=self.slot, stop=stop)

    def cli(self, *args):
        config = self.root / "config" / "config.json"
        doc = self.cfg.model_dump(mode="json")
        # SecretStr is redacted by model_dump; the exact inventory pins the plan.
        doc["inventory"]["postgres_admin_dsn"] = (
            self.inventory.postgres_admin_dsn.get_secret_value()
        )
        provision.write_document(config, doc)
        result = subprocess.run(
            [
                sys.executable,
                HERE / "managed_dispatch.py",
                "--config",
                config,
                "--slot-directory",
                self.slot,
                *args,
            ],
            capture_output=True,
            check=False,
            env={},
            timeout=12,
        )
        assert not result.stderr
        return result.returncode, json.loads(result.stdout)


@contextmanager
def publisher(fixture, subject, at_identity=lambda: None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self):
            token = fixture.tokens[subject]["recording"]
            if (
                self.headers.get("Authorization") != "Bearer " + token
                or self.path != "/v1/recording-publish/identity"
            ):
                self.send_error(403)
                return
            at_identity()
            body = b'{"codec":1,"scope":"recording_publish"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = fixture.lanes[subject].plan.storage_port
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(2)


@pytest.fixture
def host(tmp_path):
    return Fixture(tmp_path)


def test_discovery_fair_slot_new_lane_and_tombstoned_cursor(host, monkeypatch):
    extraction = []

    def tick(config, stop, *, admit):
        assert admit()
        extraction.append(config.journal_namespace)
        return True

    monkeypatch.setattr(worker, "run_extraction_tick", tick)
    assert host.dispatch() == managed.DispatchReport(
        "done", recording_slot.Result("no_enabled_lane")
    )
    host.request("alpha")
    assert host.provision() == {"alpha": "ready"}
    host.toggle_recording("alpha")
    with publisher(host, "alpha"):
        assert host.dispatch().recording == recording_slot.Result("idle", "alpha")
        host.request("zeta")
        assert host.provision() == {"zeta": "ready"}
        host.toggle_recording("zeta")
        with publisher(host, "zeta"):
            assert host.dispatch().recording == recording_slot.Result("idle", "zeta")
            host.remove("zeta")
            assert host.dispatch().recording == recording_slot.Result("idle", "alpha")
    assert extraction == ["alpha", "alpha", "zeta", "alpha"]
    assert (host.lanes["zeta"].root / "extraction.json").exists()
    assert not (host.inventory.managed_runtime_resources_directory / "slot").exists()
    assert not (host.inventory.managed_runtime_resources_directory / "recording-slot.json").exists()


def test_descriptor_before_ready_never_admits_either_worker(host, monkeypatch):
    native = Mock(side_effect=AssertionError("native launch"))
    extraction = Mock(side_effect=AssertionError("extraction launch"))
    monkeypatch.setattr(recording_slot, "_worker", native)
    monkeypatch.setattr(worker, "run_extraction_tick", extraction)
    host.request("alpha")
    original_finish = host.directory.finish_initialization

    def finish(subject, *, ready):
        assert (host.inventory.managed_runtime_directory / "alpha.json").is_file()
        assert host.dispatch() == managed.DispatchReport(
            "done", recording_slot.Result("no_enabled_lane")
        )
        return original_finish(subject, ready=ready)

    monkeypatch.setattr(host.directory, "finish_initialization", finish)
    assert host.provision() == {"alpha": "ready"}
    native.assert_not_called()
    extraction.assert_not_called()


@pytest.mark.parametrize("retire", ["disable", "remove"])
def test_disable_or_remove_during_real_native_preflight_never_claims(host, monkeypatch, retire):
    host.request("alpha")
    assert host.provision() == {"alpha": "ready"}
    host.toggle_recording("alpha")
    intake = RecordingIntake(host.lanes["alpha"].root / "spool")
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 16000, 16000, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 16000)
    audio.seek(0)
    accepted = intake.accept(
        audio,
        collection_channel_id="fixture:recording",
        source="synthetic",
        source_id=None,
        started_at="2026-01-01T00:00:00Z",
        media_type="audio/wav",
    )
    before = intake.get(accepted.id)
    monkeypatch.setattr(worker, "run_extraction_tick", lambda cfg, stop, *, admit: admit())
    with publisher(host, "alpha", at_identity=lambda: getattr(host, retire)("alpha")):
        result = host.dispatch()
    assert result.recording == recording_slot.Result("refused", "alpha")
    assert result.extraction == {"alpha": "not_admitted"}
    assert intake.get(accepted.id) == before
    assert host.dispatch().extraction == {}


def test_recording_writes_and_flushes_under_lifecycle_lock_not_while_waiting(host, monkeypatch):
    host.request("alpha")
    assert host.provision() == {"alpha": "ready"}
    host.toggle_recording("alpha")
    writer_entered = Event()
    disabled = Event()

    def admin():
        assert writer_entered.wait(3)
        host.disable("alpha")
        disabled.set()

    thread = Thread(target=admin)
    thread.start()

    class Input(io.BytesIO):
        granting = False

        def write(self, data):
            if data == b"grant\n":
                self.granting = True
                writer_entered.set()
                assert not disabled.wait(0.05)
            return super().write(data)

        def flush(self):
            if self.granting:
                assert not disabled.wait(0.05)
            return super().flush()

    class Output:
        stage = 0

        def readline(self, _limit):
            self.stage += 1
            if self.stage == 1:
                return recording_slot._AWAITING
            assert disabled.wait(3), "admin must not wait for the worker's result"
            return json.dumps(dict(recording_slot._REPORT, status="idle")).encode() + b"\n"

        def close(self):
            pass

    native = Mock(stdin=Input(), stdout=Output())
    native.__enter__ = Mock(return_value=native)
    native.__exit__ = Mock(return_value=False)
    native.wait.return_value = 0
    monkeypatch.setattr(recording_slot.subprocess, "Popen", lambda *a, **kw: native)
    monkeypatch.setattr(worker, "run_extraction_tick", lambda cfg, stop, *, admit: admit())
    try:
        result = host.dispatch()
    finally:
        thread.join(3)
    assert result.recording == recording_slot.Result("idle", "alpha")
    assert result.extraction == {"alpha": "not_admitted"}
    assert native.stdin.granting and disabled.is_set()


@pytest.mark.parametrize("disable_at", ["register", "fetch", "process"])
def test_extraction_fences_poll_and_each_drain_job_without_locking_remote(
    host, monkeypatch, disable_at
):
    host.request("alpha")
    assert host.provision() == {"alpha": "ready"}
    actions = []

    def request(req):
        assert req.headers["Authorization"] == "Bearer " + host.tokens["alpha"]["extraction"]
        action = req.url.path.rsplit("/", 1)[-1]
        actions.append(action)
        if action == disable_at:
            host.disable("alpha")  # Real exclusive lifecycle write, inside the HTTP call.
        payloads = {
            "identity": {"codec": 1, "module": "extraction"},
            "register": {"codec": 1, "status": "ready"},
            "fetch": {"codec": 1, "status": "idle", "delivery": None},
        }
        return httpx.Response(200, json=payloads[action])

    def runs(service):
        actions.append("runs")
        now = datetime.now(UTC)
        return [
            SystemRecord(
                id=new_id(),
                revision=1,
                data_type="extraction_run",
                writer="extraction",
                event_start=None,
                event_end=None,
                created_at=now,
                updated_at=now,
                payload={"status": "queued"},
            )
            for _ in range(2)
        ]

    def process(service, run_id):
        actions.append("process")
        assert disable_at == "process"  # stand-in for model work; it can finish after disable
        host.disable("alpha")
        actions.append("finished")

    monkeypatch.setattr(httpx, "HTTPTransport", lambda **kw: httpx.MockTransport(request))
    monkeypatch.setattr(worker.BoundedExtraction, "runs", runs)
    monkeypatch.setattr(worker.BoundedExtraction, "process", process)
    result = host.dispatch()
    expected = ["identity", "identity", "register"]
    if disable_at in ("fetch", "process"):
        expected += ["fetch"]
    if disable_at == "process":
        expected += ["runs", "process", "finished"]
    assert actions == expected
    assert result.extraction == {"alpha": "not_admitted"}
    assert host.dispatch().extraction == {}
    assert actions == expected


def test_held_claim_survives_removed_lane_and_reconciles_only_matching_token(host):
    host.request("alpha")
    assert host.provision() == {"alpha": "ready"}
    binding = Binding("alpha", lambda: Snapshot(Readiness.READY), lambda _: None)
    with recording_slot._slot(
        host.inventory.managed_runtime_resources_directory, (binding,), directory=host.slot
    ).acquire() as lease:
        assert lease is not None
        lease.hold()
    host.remove("alpha")
    result = host.dispatch()
    assert result.recording == recording_slot.Result("slot_held", "alpha", lease.claim.token)
    assert result.status == "degraded"
    code, data = host.cli("--pending")
    assert code == 1 and data["recording"]["token"] == lease.claim.token
    assert host.cli("--resolve", "0" * 32)[0] == 1
    assert host.cli("--resolve", lease.claim.token)[0] == 0
    code, data = host.cli("--once")
    assert code == 0 and data["recording"]["status"] == "no_enabled_lane"
    assert host.cli("--init")[0] == 1  # never reset existing state


def test_fail_closed_on_mismatched_binding_and_no_work_on_stop(host, monkeypatch):
    host.request("alpha")
    assert host.provision() == {"alpha": "ready"}
    forbidden = Mock(side_effect=AssertionError("worker should not start"))
    monkeypatch.setattr(managed, "dispatch", forbidden)
    monkeypatch.setattr(worker, "run_extraction_tick", forbidden)
    stop = Event()
    stop.set()
    assert host.dispatch(stop=stop) == managed.DispatchReport("stopped")
    assert managed.dispatch_once(provision.HostConfig(), slot_directory=Path("missing")) == (
        managed.DispatchReport("disabled")
    )
    path = host.lanes["alpha"].root / "extraction.json"
    cfg = provision.read_document(path)
    assert cfg is not None
    path.write_text(json.dumps(dict(cfg, storage_url="http://127.0.0.1:2")))
    assert host.dispatch() == managed.DispatchReport("unavailable")
    forbidden.assert_not_called()
