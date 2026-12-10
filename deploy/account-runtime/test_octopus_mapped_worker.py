"""Real disposable SQLite/layout/lifecycle/policy; no network, subprocess work or GPU."""

from __future__ import annotations

import io
import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.module_manifests import discover_installed_modules
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile
from pydantic import ValidationError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import mapped_extraction
    import mapped_lane_layout as layout
    import octopus_mapped_worker as worker
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux mapped worker")
SUBJECT = "lane"
CLAIM = "a" * 24
CANARY = "SYNTHETIC_PRIVATE_ERROR"


def request(op="prepare", config=None, **overrides):
    fields = {"version": 1, "op": op, "subject": SUBJECT}
    if op != "unclaimed":
        fields["claim"] = CLAIM
    if config is not None:
        fields["configuration"] = config
    return worker.WorkerRequest.model_validate(fields | overrides)


def write(path, raw):
    path.write_bytes(raw)
    path.chmod(0o600)


def snapshot(root):
    """No atime assertion: even legitimate readonly reads may advance atime."""
    result = {}
    for path in (root, *sorted(root.rglob("*"))):
        info = path.lstat()
        result[str(path.relative_to(root))] = (
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_mtime_ns,
            info.st_ctime_ns,
            path.read_bytes() if stat.S_ISREG(info.st_mode) else None,
        )
    return result


@dataclass
class Lane:
    root: Path
    directory: AccountDirectory
    admin: object
    controls: AccountModuleControls
    config: dict

    @property
    def path(self):
        return self.root / "resources" / SUBJECT

    def run(self, op="prepare", config=False, **fields):
        return worker.run(self.root, request(op, self.config if config else None, **fields))

    def ready(self):
        assert self.directory.finish_initialization(SUBJECT, ready=True)

    def enabled(self, value=True, *, operator=False, revision=1):
        self.controls.update(
            "recording_upload",
            ModulePreference(enabled=value, expected_revision=revision),
            operator=operator,
        )


@pytest.fixture
def lane(tmp_path):
    for name in worker._ROOTS:
        (tmp_path / name).mkdir(mode=0o700)
    directory = AccountDirectory(tmp_path / "directory/accounts.json")
    admin = directory.bootstrap(subject="operator").credential
    user = directory.create(admin, subject=SUBJECT).credential
    assert directory.request_initialization(user) == "pending"
    # Actual settings/layout helper prepares stock SQLite and cutover receipt.
    settings = MultiuserSettings.model_validate(
        {
            "mode": "production",
            "accounts": [
                {
                    "storage_url": f"http://127.0.0.1:{19101 + i}",
                    "public_origin": "http://127.0.0.1:19201",
                    "bindings": [
                        {
                            "subject": f"static-{i}",
                            "role": "user",
                            "token": key * 43,
                            "storage_token": token * 43,
                        }
                    ],
                }
                for i, (key, token) in enumerate((("A", "B"), ("C", "D")))
            ],
            "account_directory_file": tmp_path / "directory/accounts.json",
            "managed_runtime_directory": tmp_path / "registry",
            "managed_runtime_resources_directory": tmp_path / "resources",
            "account_module_settings_directory": tmp_path / "policy",
            "approved_model_base_urls": ["https://model.invalid/v1"],
        }
    )
    assert (
        layout.run(settings, "prepare", layout.LaneRequest(version=1, subject=SUBJECT, claim=CLAIM))
        == "prepared"
    )
    executable = tmp_path / "offline-synthetic"
    executable.write_text("#!/bin/sh\nexit 99\n")
    executable.chmod(0o700)
    profile = "ear-native/0.1.0+synthetic"
    origin = "http://127.0.0.1:19001"
    config = {
        "recording": {
            "spool_root": "/ear-c32/spool",
            "scratch_dir": "/ear-c32/scratch",
            "module_state_dir": "/ear-c32/worker-policy",
            "offline_isolated": True,
            "adapter_version": profile,
            "storage_url": origin,
            "storage_token": "r" * 43,
            "launcher_argv": [str(executable)],
            "ffmpeg_path": str(executable),
            "ffprobe_path": str(executable),
        },
        "extraction": {
            "module": "extraction",
            "consumer": "extraction.jobs",
            "storage_url": origin,
            "storage_token": "e" * 43,
            "gateway_url": "http://127.0.0.1:19002",
            "model": "default",
            "journal_namespace": SUBJECT,
            "state_dir": "/ear-c32/extraction-state",
            "activity_min_duration_minutes": 1,
            "managed_recording_notes": {
                "rule_id": "01900000-0000-7000-8000-000000000001",
                "adapter_version": profile,
            },
        },
        "writer": {
            "version": 1,
            "subject": SUBJECT,
            "storage_url": origin,
            "gateway_port": 19002,
            "storage_token": "w" * 43,
            "approved_base_urls": ["https://model.invalid/v1"],
        },
    }
    return Lane(
        tmp_path,
        directory,
        admin,
        AccountModuleControls(tmp_path / "policy", SUBJECT, discover_installed_modules()),
        config,
    )


@pytest.fixture(autouse=True)
def forbid_work(monkeypatch):
    # main is a one-shot CLI: isolate its process umask/signal changes when
    # invoked in pytest's process, so unrelated suites keep their own posture.
    previous_mask = os.umask(0o077)
    os.umask(previous_mask)
    previous_alarm = signal.getsignal(signal.SIGALRM)

    def forbidden(*args, **kwargs):
        raise AssertionError("network/process/model work forbidden")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(mapped_extraction.mvp_worker, "run_extraction_tick", forbidden)
    try:
        yield
    finally:
        os.umask(previous_mask)
        signal.signal(signal.SIGALRM, previous_alarm)


def test_prepare_emits_stock_config_authoritative_binding_and_complete_pins(lane):
    db = lane.path / "spool/intake.sqlite3"
    original = db.stat(), db.read_bytes()
    result = worker._run(lane.root, request(config=lane.config))
    assert result["status"] == "prepared"
    paths = {name: lane.root / name for name in worker._ROOTS}
    paths.update(root=lane.path, spool=lane.path / "spool", blobs=lane.path / "spool/blobs")
    paths["model-profile"] = lane.path / "model-profile"
    paths.update({name: lane.path / name for name in worker._ADDED})
    assert set(result) == {"status", "pins"} and set(result["pins"]) == set(paths)
    for name, path in paths.items():
        info = path.stat()
        assert result["pins"][name] == [
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
        ]
        assert all(type(v) is int for v in result["pins"][name])
        assert stat.S_IMODE(info.st_mode) == 0o700
    for name, source in (
        (worker._FILES[0], "recording"),
        (worker._FILES[1], "extraction"),
        (worker._FILES[3], "writer"),
    ):
        assert json.loads((lane.path / name).read_bytes()) == lane.config[source]
    binding = mapped_extraction.ExtractionBinding.model_validate_json(
        (lane.path / "extraction-config/binding.json").read_bytes()
    )
    assert (
        binding.subject == SUBJECT
        and binding.rule_id == lane.config["extraction"]["managed_recording_notes"]["rule_id"]
    )
    assert binding.storage_token.get_secret_value() == lane.config["extraction"]["storage_token"]
    for name, device, inode in (
        ("directory", binding.directory_device, binding.directory_inode),
        ("extraction-state", binding.state_device, binding.state_inode),
    ):
        assert (device, inode) == tuple(result["pins"][name][:2])
    assert db.stat().st_ino == original[0].st_ino and db.read_bytes() == original[1]
    assert lane.directory.runtime_status(SUBJECT) == ("active", "pending")
    assert list((lane.path / "worker-policy").iterdir()) == []
    assert list((lane.path / "gateway-journal").iterdir()) == []
    for path in lane.path.rglob("*.json"):
        assert path.stat().st_mode & 0o777 == 0o600
    receipt = json.loads((lane.path / worker._RECEIPT).read_bytes())
    assert receipt["claim"] == CLAIM and receipt["pins"] == result["pins"]
    rendered = json.dumps(result)
    assert "sha256" not in rendered and "claim" not in rendered
    assert all(token not in rendered for token in ("r" * 43, "e" * 43, "w" * 43))


def test_exact_replays_never_write_or_rearm_and_preserve_new_jobs(lane, monkeypatch):
    assert lane.run(config=True)["status"] == "prepared"
    intake = RecordingIntake(lane.path / "spool")
    job = intake.accept(
        io.BytesIO(b"RIFF\0\0\0\0WAVE"),
        collection_channel_id="fixture:recording",
        source="synthetic",
        source_id=None,
        started_at="2026-01-01T00:00:00Z",
        media_type="audio/wav",
    )
    before = snapshot(lane.root)
    forbidden = Mock(side_effect=AssertionError("replay write/constructor/arm forbidden"))
    monkeypatch.setattr(RecordingIntake, "__init__", forbidden)
    monkeypatch.setattr(RecordingIntake, "arm_new_uploads", forbidden)
    monkeypatch.setattr(worker, "_write_new", forbidden)
    monkeypatch.setattr(PrivateSettingsFile, "write", forbidden)
    for op, status in (("prepare", "prepared"), ("verify", "verified")):
        for config in (False, True):
            assert lane.run(op, config=config)["status"] == status
    assert snapshot(lane.root) == before
    assert intake._cutover() == 0 and intake.recent_receipts()[0]["id"] == job.id
    forbidden.assert_not_called()


def test_missing_configuration_does_not_create_runtime_dirs(lane):
    before = snapshot(lane.root)
    assert lane.run() == {"status": "unknown"}
    assert lane.run("verify") == {"status": "unknown"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("name", [*worker._ADDED, worker._INTENT])
@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_never_adopts_arbitrary_preexisting_runtime_paths(lane, name, kind):
    path = lane.path / name
    if kind == "directory":
        path.mkdir(0o700)
    else:
        path.symlink_to(lane.root / "missing")
    before = snapshot(lane.root)
    assert lane.run(config=True) == {"status": "unknown"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("at", [worker._INTENT, *worker._FILES])
def test_crash_pre_receipt_remains_unknown_no_adoption(lane, monkeypatch, at):
    original = worker._write_new

    def fail(path, raw):
        original(path, raw)
        if path == lane.path / at:
            raise OSError(CANARY)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_write_new", fail)
        assert lane.run(config=True) == {"status": "unknown"}
    assert (lane.path / worker._INTENT).is_file()
    assert not (lane.path / worker._RECEIPT).exists()
    before = snapshot(lane.root)
    for op in ("prepare", "verify", "probe"):
        assert lane.run(op, config=op != "probe") == {"status": "unknown"}
    assert snapshot(lane.root) == before


def test_lost_final_receipt_ack_is_verified_without_rewriting(lane, monkeypatch):
    original = worker._write_new

    def fail(path, raw):
        original(path, raw)
        if path.name == worker._RECEIPT:
            raise OSError(CANARY)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_write_new", fail)
        assert lane.run(config=True) == {"status": "unknown"}
    before = snapshot(lane.root)
    assert lane.run(config=True)["status"] == "prepared"
    assert lane.run("verify")["status"] == "verified"
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("file", [worker._INTENT, worker._RECEIPT, *worker._FILES])
def test_protected_bytes_are_exact_not_semantic_replay(lane, file):
    assert lane.run(config=True)["status"] == "prepared"
    path = lane.path / file
    path.write_bytes(path.read_bytes() + b" ")
    before = snapshot(lane.root)
    assert lane.run(config=True) == {"status": "unknown"}
    assert lane.run("verify") == {"status": "unknown"}
    assert lane.run("probe") == {"status": "unknown"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("name", [*worker._ADDED, "spool", "model-profile", "directory", "policy"])
def test_replaced_directory_inode_or_owner_is_not_adopted(lane, name):
    assert lane.run(config=True)["status"] == "prepared"
    path = lane.root / name if name in worker._ROOTS else lane.path / name
    old = path.with_name(path.name + "-old")
    path.rename(old)
    path.mkdir(0o700)
    for file in old.iterdir():
        if file.is_file():
            write(path / file.name, file.read_bytes())
    before = snapshot(lane.root)
    assert lane.run("verify") == {"status": "unknown"}
    assert lane.run(config=True) == {"status": "unknown"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("defect", ["claim", "cutover", "lost-layout", "lost-db", "sqlite-wal"])
def test_stock_layout_is_always_verified_before_runtime_changes(lane, defect, monkeypatch):
    fields = {}
    if defect == "claim":
        fields["claim"] = "b" * 24
    elif defect == "cutover":
        with closing(sqlite3.connect(lane.path / "spool/intake.sqlite3")) as db, db:
            db.execute("UPDATE audio_cutover SET skip_through=1")
    elif defect == "lost-layout":
        (lane.path / "layout.json").unlink()
    elif defect == "lost-db":
        (lane.path / "spool/intake.sqlite3").unlink()
    else:
        write(lane.path / "spool/intake.sqlite3-wal", b"")
    forbidden = Mock(side_effect=AssertionError("must not initialize a broken layout"))
    monkeypatch.setattr(worker, "_write_new", forbidden)
    monkeypatch.setattr(RecordingIntake, "__init__", forbidden)
    monkeypatch.setattr(RecordingIntake, "arm_new_uploads", forbidden)
    before = snapshot(lane.root)
    assert lane.run(config=True, **fields) == {"status": "unknown"}
    assert snapshot(lane.root) == before
    forbidden.assert_not_called()


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("recording", "spool_root", "/ear-c32/resources/lane/spool"),
        ("recording", "scratch_dir", "/ear-c32/spool"),
        ("recording", "module_state_dir", "/elsewhere/worker-policy"),
        ("recording", "offline_isolated", 1),
        ("recording", "adapter_version", "unbound"),
        ("recording", "storage_token", "short"),
        ("recording", "launcher_argv", ["/missing-executable"]),
        ("recording", "ffmpeg_path", "/tmp/../bin/ffmpeg"),
        ("extraction", "module", "dependency"),
        ("extraction", "consumer", "other"),
        ("extraction", "journal_namespace", "sibling"),
        ("extraction", "state_dir", "/ear-c32/resources/lane/extraction-state"),
        ("extraction", "model", "other"),
        ("extraction", "schedule", {"start": "2026-01-01T00:00:00Z", "every_seconds": 60}),
        ("extraction", "max_jobs_per_tick", 2),
        ("extraction", "max_events_per_tick", True),
        ("extraction", "managed_recording_notes", None),
        ("extraction", "gateway_url", "http://127.0.0.1:19003"),
        ("extraction", "storage_url", "http://127.0.0.1:19003"),
        ("writer", "subject", "sibling"),
        ("writer", "version", True),
        ("writer", "gateway_port", True),
        ("writer", "gateway_port", 19001),
        ("writer", "gateway_port", "19002"),
        ("writer", "gateway_port", 65536),
        ("writer", "storage_url", "http://127.0.0.1:019001"),
        ("writer", "storage_url", "http://127.0.0.1:19001/"),
        ("writer", "storage_url", "http://localhost:19001"),
        ("writer", "storage_url", "http://127.0.0.1:19001?secret"),
        ("writer", "storage_token", CANARY),
        ("writer", "approved_base_urls", ["http://model.invalid"]),
        ("writer", "approved_base_urls", ["https://model.invalid", "https://model.invalid"]),
        ("writer", "approved_base_urls", []),
        ("writer", "account_models_disabled", True),
        ("writer", "account_models_disabled", 0),
        ("writer", "extra", "forbidden"),
    ],
)
def test_config_expected_bindings_are_validated_before_creating_anything(
    lane, section, field, value
):
    lane.config[section][field] = value
    before = snapshot(lane.root)
    assert lane.run(config=True) == {"status": "unknown"}
    assert snapshot(lane.root) == before


def test_explicit_no_models_worker_binding_is_prepared_and_verified(lane):
    lane.config["writer"].update(account_models_disabled=True, approved_base_urls=[])
    assert lane.run(config=True)["status"] == "prepared"
    assert lane.run("verify", config=True)["status"] == "verified"
    assert (
        json.loads((lane.path / "gateway-writer/writer.json").read_bytes()) == lane.config["writer"]
    )


def test_config_replay_requires_same_plan_bytes_and_profile(lane):
    assert lane.run(config=True)["status"] == "prepared"
    before = snapshot(lane.root)
    lane.config["recording"]["storage_token"] = "x" * 43
    assert lane.run("verify", config=True) == {"status": "unknown"}
    assert lane.run(config=True) == {"status": "unknown"}
    assert lane.run("verify")["status"] == "verified"
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("state", ["disabled", "removed", "pending", "uninitialized", "blocked"])
def test_probe_lifecycle_not_ready_is_disabled_without_work(lane, state):
    assert lane.run(config=True)["status"] == "prepared"
    lane.enabled()
    if state in {"disabled", "removed"}:
        getattr(lane.directory, "disable" if state == "disabled" else "remove")(
            lane.admin, subject=SUBJECT, expected_revision=1
        )
    elif state != "pending":
        path = lane.root / "directory/accounts.json"
        data = json.loads(path.read_bytes())
        next(entry for entry in data["accounts"] if entry["subject"] == SUBJECT)[
            "initialization"
        ] = state
        write(path, json.dumps(data).encode())
    before = snapshot(lane.root)
    assert lane.run("probe") == {"status": "disabled"}
    assert snapshot(lane.root) == before


def test_probe_reads_authoritative_policy_not_stale_worker_projection(lane):
    assert lane.run(config=True)["status"] == "prepared"
    lane.ready()
    # A stale on projection cannot override absent/default-off source policy.
    projection = lane.path / "worker-policy/module-center-state.json"
    write(projection, b'{"version":3,"recording_upload_enabled":true}\n')
    before = snapshot(lane.root)
    assert lane.run("probe") == {"status": "disabled"}
    assert snapshot(lane.root) == before
    lane.enabled()
    before = snapshot(lane.root)
    assert lane.run("probe") == {"status": "ready"}
    assert snapshot(lane.root) == before
    lane.enabled(False, operator=True)
    before = snapshot(lane.root)
    assert lane.run("probe") == {"status": "disabled"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize("missing", ["policy", "lifecycle", "marker"])
def test_probe_invalid_authority_is_unknown_not_disabled(lane, missing):
    assert lane.run(config=True)["status"] == "prepared"
    lane.ready()
    lane.enabled()
    if missing == "policy":
        write(lane.root / "policy/global.json", b"malformed")
    elif missing == "lifecycle":
        write(lane.root / "directory/accounts.json", b"malformed")
    else:
        (lane.root / "directory/accounts.json.initialized").unlink()
    before = snapshot(lane.root)
    assert lane.run("probe") == {"status": "unknown"}
    assert snapshot(lane.root) == before


def test_fresh_prepare_cannot_publish_or_create_after_lifecycle_disable(lane):
    lane.directory.disable(lane.admin, subject=SUBJECT, expected_revision=1)
    before = snapshot(lane.root)
    assert lane.run(config=True) == {"status": "unknown"}
    assert snapshot(lane.root) == before
    assert not (lane.root / "registry/lane.json").exists()


@pytest.mark.parametrize(
    ("which", "kind"),
    [(a, b) for a in ("registry", "resources") for b in ("file", "directory", "symlink")],
)
def test_unclaimed_proves_both_absent_and_never_follows_dangling_symlink(lane, which, kind):
    subject = "fresh"
    assert lane.run("unclaimed", subject=subject) == {"status": "unclaimed"}
    path = lane.root / which / (subject + ".json" if which == "registry" else subject)
    if kind == "symlink":
        path.symlink_to(lane.root / "missing")
    elif kind == "directory":
        path.mkdir(0o700)
    else:
        write(path, b"{}")
    before = snapshot(lane.root)
    assert lane.run("unclaimed", subject=subject) == {"status": "unknown"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize(
    "fields",
    [
        {"version": True},
        {"version": 2},
        {"op": "publish"},
        {"subject": "../lane"},
        {"claim": None},
        {"claim": "b" * 23},
        {"extra": "forbidden"},
        {"op": "probe", "configuration": {}},
        {"op": "verify", "configuration": None},
        {"op": "unclaimed"},
        {"op": "unclaimed", "claim": None},
        {"configuration": {"recording": {}, "extraction": {}}},
        {"configuration": {"recording": {}, "extraction": {}, "writer": {}, "extra": {}}},
    ],
)
def test_request_schema_is_strict(fields):
    raw = {"version": 1, "op": "prepare", "subject": SUBJECT, "claim": CLAIM} | fields
    with pytest.raises((ValidationError, worker.WorkerUnavailable)):
        worker.WorkerRequest.model_validate(raw)


def test_cli_strict_frames_bounded_pipe_sanitized_output(lane, monkeypatch, capsys):
    monkeypatch.setattr(worker, "_ROOT", lane.root)
    monkeypatch.setattr(sys, "argv", ["octopus_mapped_worker.py"])
    posture = Mock()
    monkeypatch.setattr(worker, "_posture", posture)
    valid = request(config=lane.config).model_dump(exclude_none=True)
    raw = json.dumps(valid).encode()

    def call(body):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(body)))
        code = worker.main()
        out, err = capsys.readouterr()
        assert not err
        assert all(token not in out for token in (CANARY, "r" * 43, "e" * 43, "w" * 43))
        return code, json.loads(out)

    for bad in (
        b"x" * 32769,
        b"{} {}",
        b"[]",
        b"{",
        b' {"version":NaN}',
        raw[:-1] + b',"claim":"' + CLAIM.encode() + b'"}',
        raw.replace(b'"model": "default"', b'"model":"default","model":"default"'),
        raw.decode().encode("utf-16"),
        raw + b"\xff",
    ):
        assert call(bad) == (1, {"status": "unknown"})
    posture.assert_not_called()
    # Exactly the input bound is permitted, including trailing JSON whitespace.
    code, result = call(raw + b" " * (32768 - len(raw)))
    assert code == 0 and result["status"] == "prepared"
    posture.assert_called_once_with(lane.root, "prepare")
    before = snapshot(lane.root)
    monkeypatch.setattr(worker, "_posture", Mock(side_effect=RuntimeError(CANARY + "w" * 43)))
    assert call(raw) == (1, {"status": "unknown"})
    assert snapshot(lane.root) == before


def test_cli_real_identity_gate_refuses_without_writes(lane, monkeypatch, capsys):
    monkeypatch.setattr(worker, "_ROOT", lane.root)
    monkeypatch.setattr(sys, "argv", ["octopus_mapped_worker.py"])
    raw = request(config=lane.config).model_dump_json().encode()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    before = snapshot(lane.root)
    if os.getresuid() != (10001,) * 3:
        assert worker.main() == 1
        out, err = capsys.readouterr()
        assert json.loads(out) == {"status": "unknown"} and not err
        assert snapshot(lane.root) == before


def test_readonly_posture_checks_all_caps_groups_and_operation_mount_flags(lane, monkeypatch):
    real_open = open
    ids = (10001,) * 3
    posture_fields = "NoNewPrivs:\t1\n" + "".join(
        key + ":\t0\n" for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
    )
    operation = "verify"
    flags = {name: os.ST_RDONLY for name in worker._ROOTS}

    def opened(path, *args, **kwargs):
        if path == "/proc/self/status":
            return io.StringIO(posture_fields)
        return real_open(path, *args, **kwargs)

    def statvfs(fd):
        name = Path(os.readlink(f"/proc/self/fd/{fd}")).name
        return SimpleNamespace(f_flag=flags[name])

    fake = SimpleNamespace(
        **(
            vars(os)
            | {
                "getresuid": lambda: ids,
                "getresgid": lambda: ids,
                "getgroups": lambda: [],
                "fstatvfs": statvfs,
            }
        )
    )
    monkeypatch.setattr(worker, "os", fake)
    monkeypatch.setattr(worker, "_private", lambda info, **kwargs: None)
    monkeypatch.setattr("builtins.open", opened)
    worker._posture(lane.root, operation)
    flags["resources"] = 0
    worker._posture(lane.root, "prepare")
    with pytest.raises(worker.WorkerUnavailable):
        worker._posture(lane.root, "probe")
    flags["resources"] = os.ST_RDONLY
    fake.getgroups = lambda: [10001]
    with pytest.raises(worker.WorkerUnavailable):
        worker._posture(lane.root, operation)
    fake.getgroups = lambda: []
    for field in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh", "NoNewPrivs"):
        original = posture_fields
        posture_fields = (
            original.replace(field + ":\t0", field + ":\t1")
            if field != ("NoNewPrivs")
            else original.replace("NoNewPrivs:\t1", "NoNewPrivs:\t0")
        )
        with pytest.raises(worker.WorkerUnavailable):
            worker._posture(lane.root, operation)
        posture_fields = original


@pytest.mark.parametrize("name", [*worker._FILES, worker._INTENT, worker._RECEIPT])
@pytest.mark.parametrize("defect", ["mode", "symlink", "hardlink", "fifo"])
def test_protected_files_reject_unsafe_inode_posture_without_repair(lane, name, defect):
    assert lane.run(config=True)["status"] == "prepared"
    path = lane.path / name
    if defect == "mode":
        path.chmod(0o640)
    elif defect == "hardlink":
        os.link(path, path.with_name("linked.json"))
    else:
        old = path.with_name("retired.json")
        path.rename(old)
        if defect == "symlink":
            path.symlink_to(old)
        else:
            os.mkfifo(path, 0o600)
    before = snapshot(lane.root)
    assert lane.run("verify") == {"status": "unknown"}
    assert lane.run(config=True) == {"status": "unknown"}
    assert snapshot(lane.root) == before


def test_private_owner_gid_and_full_file_type_are_checked():
    base = dict(st_uid=os.geteuid(), st_gid=os.getegid(), st_mode=stat.S_IFDIR | 0o700, st_nlink=1)

    def info(changes=None):
        fields = base | (changes or {})
        return os.stat_result(
            (
                fields["st_mode"],
                1,
                0,
                fields["st_nlink"],
                fields["st_uid"],
                fields["st_gid"],
                0,
                0,
                0,
                0,
            )
        )

    worker._private(info(), directory=True)
    for changes in (
        {"st_uid": os.geteuid() + 1},
        {"st_gid": os.getegid() + 1},
        {"st_mode": stat.S_IFDIR | 0o750},
        {"st_mode": stat.S_IFREG | 0o700},
    ):
        with pytest.raises(worker.WorkerUnavailable):
            worker._private(info(changes), directory=True)
    base["st_mode"] = stat.S_IFREG | 0o600
    worker._private(info())
    with pytest.raises(worker.WorkerUnavailable):
        worker._private(info({"st_nlink": 2}))


def test_no_runtime_constructor_or_arm_even_on_first_prepare(lane, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("spool constructor/arm forbidden"))
    monkeypatch.setattr(RecordingIntake, "__init__", forbidden)
    monkeypatch.setattr(RecordingIntake, "arm_new_uploads", forbidden)
    assert lane.run(config=True)["status"] == "prepared"
    assert lane.run("verify")["status"] == "verified"
    forbidden.assert_not_called()


def test_prepare_holds_real_lifecycle_lock_and_writes_only_runtime_files(lane, monkeypatch):
    import fcntl

    original = worker._write_new
    seen = []

    def write_locked(path, raw):
        assert path.is_relative_to(lane.path)
        fd = os.open(lane.root / "directory", os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        seen.append(str(path.relative_to(lane.path)))
        return original(path, raw)

    monkeypatch.setattr(worker, "_write_new", write_locked)
    assert lane.run(config=True)["status"] == "prepared"
    assert seen == [worker._INTENT, *worker._FILES, worker._RECEIPT]


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_fresh_prepare_rejects_preexisting_publication(lane, kind):
    target = lane.root / "registry/lane.json"
    if kind == "symlink":
        target.symlink_to(lane.root / "missing")
    else:
        write(target, b"{}")
    before = snapshot(lane.root)
    assert lane.run(config=True) == {"status": "unknown"}
    assert snapshot(lane.root) == before


def test_binding_rejects_copied_directory_or_injected_state_pin(lane):
    assert lane.run(config=True)["status"] == "prepared"
    path = lane.path / "extraction-config/binding.json"
    data = json.loads(path.read_bytes())
    for name in ("directory_inode", "state_inode"):
        changed = data | {name: data[name] + 1}
        write(path, worker._encode(changed))
        assert lane.run("verify") == {"status": "unknown"}
        assert lane.run("probe") == {"status": "unknown"}


def test_unsupported_cli_argv_never_reads_configuration_or_touches_roots(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["octopus_mapped_worker.py", "prepare"])
    stream = Mock()
    stream.read.side_effect = AssertionError("wrong argv must be rejected before stdin")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stream))
    assert worker.main() == 1
    out, err = capsys.readouterr()
    assert json.loads(out) == {"status": "unknown"} and not err
    stream.read.assert_not_called()


@pytest.mark.parametrize(
    "raw", [b'{"timeout":1e999}', b'{"x":"\\ud800"}', b'{"x":9223372036854775808}']
)
def test_strict_decoder_rejects_nonfinite_overflow_and_invalid_unicode(raw):
    with pytest.raises(ValueError):
        worker._decode(raw)


def test_optional_offline_socket_settings_are_validated_without_connecting(lane):
    lane.config["recording"]["offline_sockets"] = {
        "decode": "/offline/decode.sock",
        "recognize": "/offline/recognize.sock",
    }
    assert lane.run(config=True)["status"] == "prepared"
    before = snapshot(lane.root)
    assert lane.run("probe") == {"status": "disabled"}
    assert lane.run("verify")["status"] == "verified"
    assert snapshot(lane.root) == before


def gateway_proof(lane):
    """Create only a disposable stock Journal, never a Gateway server or recovery."""
    sys.path.insert(0, str(HERE))
    try:
        from octopus_mapped_services import open_journal
    finally:
        sys.path.pop(0)
    root = lane.path / "gateway-journal"
    with open_journal(root, SUBJECT, initialize=True):
        info = (root / "journal.sqlite3").stat()
        return {
            "version": 1,
            "subject": SUBJECT,
            "pid": 2,
            "journal_device": info.st_dev,
            "journal_inode": info.st_ino,
        }


def test_verify_proof_checks_real_journal_receipt_and_db_readonly_and_preserves_publication(lane):
    assert lane.run(config=True)["status"] == "prepared"
    proof = gateway_proof(lane)
    publication = {"synthetic": True}
    write(lane.root / "registry/lane.json", worker._encode(publication))
    before = snapshot(lane.root)
    assert lane.run("verify", gateway_proof=proof, publication=publication)["status"] == "verified"
    assert snapshot(lane.root) == before
    assert lane.run("verify", gateway_proof=proof, publication={"synthetic": False}) == {
        "status": "unknown"
    }
    assert snapshot(lane.root) == before


@pytest.mark.parametrize(
    "damage",
    [
        "proof-inode",
        "proof-device",
        "receipt-inode",
        "receipt-directory",
        "receipt-lock",
        "missing-receipt",
        "missing-database",
        "database-replaced",
        "receipt-subject",
        "sqlite-header",
    ],
)
def test_helper_rejects_changed_proof_receipt_or_actual_database_readonly(lane, damage):
    assert lane.run(config=True)["status"] == "prepared"
    proof = gateway_proof(lane)
    root = lane.path / "gateway-journal"
    if damage.startswith("proof-"):
        proof[{"proof-inode": "journal_inode", "proof-device": "journal_device"}[damage]] += 1
    elif damage in {"receipt-inode", "receipt-directory", "receipt-lock", "receipt-subject"}:
        path = root / "journal.receipt.json"
        data = json.loads(path.read_bytes())
        if damage == "receipt-subject":
            data["subject"] = "other"
        else:
            field = {
                "receipt-inode": "database",
                "receipt-directory": "directory",
                "receipt-lock": "lock",
            }[damage]
            data[field][1] += 1
        write(path, worker._encode(data))
    elif damage.startswith("missing-"):
        (
            root
            / {"missing-receipt": "journal.receipt.json", "missing-database": "journal.sqlite3"}[
                damage
            ]
        ).unlink()
    elif damage == "database-replaced":
        path = root / "journal.sqlite3"
        path.rename(root / "retained.sqlite3")
        write(path, (root / "retained.sqlite3").read_bytes())
    else:
        write(root / "journal.sqlite3", b"not SQLite")
    before = snapshot(lane.root)
    assert lane.run("verify", gateway_proof=proof) == {"status": "unknown"}
    assert snapshot(lane.root) == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("version", 2),
        ("pid", 1),
        ("pid", "2"),
        ("pid", True),
        ("journal_inode", 0),
        ("journal_device", -1),
        ("subject", "../lane"),
        ("extra", CANARY),
    ],
)
def test_private_gateway_proof_is_short_strict_and_not_secret_bearing(field, value):
    proof = {"version": 1, "subject": SUBJECT, "pid": 2, "journal_device": 1, "journal_inode": 2}
    proof[field] = value
    with pytest.raises(ValidationError):
        worker.GatewayProof.model_validate(proof)


@pytest.mark.parametrize("op", ["prepare", "probe", "unclaimed"])
def test_gateway_proof_only_accepted_by_verify_and_subject_bound(op):
    proof = {"version": 1, "subject": SUBJECT, "pid": 2, "journal_device": 1, "journal_inode": 2}
    with pytest.raises(worker.WorkerUnavailable):
        request(op, gateway_proof=proof)
    with pytest.raises(worker.WorkerUnavailable):
        request("verify", gateway_proof=proof | {"subject": "other"})
