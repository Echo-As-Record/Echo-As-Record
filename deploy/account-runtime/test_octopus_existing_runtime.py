"""Real protected files, SQLite, lifecycle locks and production CLI subprocesses.

No mocked existing entrypoint/protocol child. Nonempty tests use synthetic loopback
HTTP Storage and a recognition subprocess, never GPU, production or external models.
Fresh provisioning/namespace transport tests remain separately labelled synthetic.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from ear_api.multiuser import MultiuserSettings

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import existing_accounts as bindings
    import mapped_extraction
    import mapped_recording
    import octopus_existing_runtime as m
    import recording_slot
    from fair_slot import FairSlot, Readiness
    from managed_runtime import ExistingRuntime, MappedWork, Runtime
    from provision_accounts import UnknownOutcome
    from test_existing_accounts import SUBJECTS, pin, private, put, retained_fixture, snapshot
    from test_mapped_runtime import wiring as wiring
    from test_migrate_accounts import inputs as inputs
    from test_provision_layout_backend import env as env
    from test_provision_layout_backend import split as split
    from test_recording_slot import MODEL, Lane, Publisher
finally:
    sys.path.pop(0)


@pytest.fixture
def partial(env, tmp_path):
    root = private(tmp_path / "retained")
    store = retained_fixture(root, env.config)
    data = json.loads(store.path.read_bytes())
    first, second = data["accounts"]
    first["modules"] = {
        "storage": {"state": "bound", "enabled": True},
        "recording": {"state": "bound", "enabled": True},
        "gateway": {"state": "bound", "enabled": False},
        "extraction": {"state": "bound", "enabled": False},
    }
    first["recording_cutoff"] = 0
    spool = Path(first["resources"]["spool"]["path"])
    # Only fixture creation. Runtime must never create this original worker lock.
    lock = spool / "worker.lock"
    lock.write_bytes(b"")
    lock.chmod(0o600)
    first["resources"]["spool_lock"] = pin(lock, "file")
    first["resources"]["spool_blobs"] = pin(spool / "blobs", "directory")
    second["modules"] = {
        "storage": {"state": "bound", "enabled": True},
        **{
            name: {"state": "pending", "enabled": False}
            for name in ("recording", "gateway", "extraction")
        },
    }
    second["resources"] = {"storage_config": second["resources"]["storage_config"]}
    for key in ("gateway_url", "consumer", "journal_namespace"):
        second.pop(key)
    for path in (root / SUBJECTS[1]).iterdir():
        if path.name != "storage.json":
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    env.config["accounts"][1].pop("recording_intake_root")
    env.config["accounts"][1].pop("recording_intake_owner")
    settings = MultiuserSettings.model_validate(env.config)
    for entry, account in zip(data["accounts"], settings.accounts, strict=True):
        entry["api_sha256"] = bindings.account_digest(account)
    put(store.path, data)
    config = private(tmp_path / "protected") / "api.json"
    put(config, json.loads(json.dumps(env.config, default=str)))
    policy = Path(env.config["account_module_settings_directory"])
    put(policy / "global.json", {"version": 1, "modules": {}})
    put(
        policy / f"account-{SUBJECTS[0]}.json",
        {
            "version": 1,
            "modules": {"recording_upload": {"enabled": True, "revision": 1}},
        },
    )
    for bearer in (env.static_user, env.admin):
        identity = env.directory.authenticate(bearer)
        env.directory.request_initialization(bearer)
        env.directory.finish_initialization(identity.subject, ready=True)
    directory = Path(env.config["account_directory_file"])

    def context():
        return m.Context(config, store.path, directory, policy)

    def argv(action, subject=None):
        # Same trusted bootstrap as mapped launcher, not a simulated protocol.
        return (
            sys.executable,
            "-I",
            "-B",
            "-c",
            m.launcher._BOOT.replace('"/opt/ear-c32"', repr(str(HERE))),
            str(HERE / "octopus_existing_runtime.py"),
            "--config",
            str(config),
            "--bindings",
            str(store.path),
            "--directory",
            str(directory),
            "--policy",
            str(policy),
            action,
            *((subject,) if subject else ()),
        )

    return SimpleNamespace(
        root=root,
        manifest=store.path,
        data=data,
        spool=spool,
        config=config,
        policy=policy,
        directory=directory,
        context=context,
        argv=argv,
        env=env,
    )


def cli(p, action, subject=None, stdin=""):
    return subprocess.run(
        p.argv(action, subject),
        input=stdin,
        text=True,
        capture_output=True,
        env={},
        cwd="/",
        timeout=15,
    )


def test_real_cli_empty_and_disabled_without_database_identity_writes(partial):
    p = partial
    before = snapshot(p.root)
    verified = cli(p, "verify", SUBJECTS[0])
    assert verified.returncode == 0 and verified.stderr == ""
    assert json.loads(verified.stdout)["readiness"] == "ready"
    sparse = cli(p, "verify", SUBJECTS[1])
    assert sparse.returncode == 0 and sparse.stderr == ""
    reply = json.loads(sparse.stdout)
    assert reply["readiness"] == "disabled"
    assert reply["modules"]["storage"] == {"binding": "bound", "policy": "enabled"}
    assert reply["modules"]["recording"] == {"binding": "pending", "policy": "disabled"}
    assert (
        mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=lambda: True) == "idle"
    )
    assert (
        mapped_recording.call_lane(p.argv("recording", SUBJECTS[1]), permit=lambda: True)
        == "disabled"
    )
    for subject in SUBJECTS:
        assert (
            mapped_extraction.call_lane(p.argv("extraction", subject), Event(), lambda: True)
            is False
        )
    assert snapshot(p.root) == before
    assert not (p.root / SUBJECTS[1] / "old-upload-spool").exists()
    assert not (p.root / SUBJECTS[1] / "old-extraction-progress").exists()


@pytest.mark.parametrize("enabled", [None, True])
def test_storage_only_missing_resources_never_infer_disabled(partial, enabled):
    p = partial
    p.data["accounts"][1]["modules"]["recording"]["enabled"] = enabled
    put(p.manifest, p.data)
    result = cli(p, "verify", SUBJECTS[1])
    assert result.returncode == 0
    reply = json.loads(result.stdout)
    assert reply["readiness"] == "unknown"
    assert reply["modules"]["recording"]["binding"] == "pending"
    assert reply["modules"]["recording"]["policy"] == "unknown"
    assert cli(p, "recording", SUBJECTS[1]).returncode == 1


@pytest.mark.parametrize(
    "fault", ["cutoff", "lock-missing", "db-missing", "nonempty", "policy-missing"]
)
def test_empty_execution_fail_closed_no_fresh_creation(partial, fault):
    p = partial
    if fault == "cutoff":
        p.data["accounts"][0]["recording_cutoff"] = 10
        put(p.manifest, p.data)
    elif fault == "lock-missing":
        (p.spool / "worker.lock").unlink()
    elif fault == "db-missing":
        (p.spool / "intake.sqlite3").unlink()
    elif fault == "policy-missing":
        (p.policy / f"account-{SUBJECTS[0]}.json").unlink()
    else:
        with sqlite3.connect(p.spool / "intake.sqlite3") as db:
            db.execute(
                "INSERT INTO jobs(seq,id,collection_channel_id,digest,size,kind,media,"
                "started_at,state) "
                "VALUES(1,'synthetic','fixture','opaque',1,'audio','audio/wav','synthetic','queued')"
            )
    before = snapshot(p.root)
    result = cli(p, "recording", SUBJECTS[0], "continue\n")
    assert result.returncode == 1 and result.stderr == ""
    assert json.loads(result.stdout) == {"status": "unknown"}
    assert snapshot(p.root) == before


def test_live_original_worker_lock_contention_is_unknown(partial):
    p = partial
    with (p.spool / "worker.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reply = cli(p, "verify", SUBJECTS[0])
        assert json.loads(reply.stdout)["readiness"] == "unknown"
        assert cli(p, "recording", SUBJECTS[0], "continue\n").returncode == 1


def test_real_lifecycle_disable_at_gate_cannot_return_idle(partial):
    p = partial

    def permit():
        p.env.directory.disable(p.env.admin, subject=SUBJECTS[0], expected_revision=1)
        return True

    assert mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=permit) == "refused"


def test_policy_drift_at_gate_cannot_return_idle(partial):
    p = partial

    def permit():
        put(
            p.policy / f"account-{SUBJECTS[0]}.json",
            {
                "version": 1,
                "modules": {"recording_upload": {"enabled": False, "revision": 2}},
            },
        )
        return True

    assert mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=permit) == "refused"


def test_host_veto_closes_real_child_without_idle(partial):
    assert (
        mapped_recording.call_lane(partial.argv("recording", SUBJECTS[0]), permit=lambda: False)
        == "refused"
    )


def test_enabled_extraction_is_unavailable_not_no_effect_claim(partial):
    p = partial
    p.data["accounts"][0]["modules"]["extraction"]["enabled"] = True
    put(p.manifest, p.data)
    put(
        p.policy / f"account-{SUBJECTS[0]}.json",
        {
            "version": 1,
            "modules": {"activity_notes": {"enabled": True, "revision": 1}},
        },
    )
    before = snapshot(p.root)
    result = cli(p, "extraction", SUBJECTS[0])
    assert result.returncode == 1 and result.stdout == '{"status":"unavailable"}\n'
    assert snapshot(p.root) == before


def test_incremental_resources_accept_additions_reject_existing_identity_replacement(partial):
    p = partial
    store = p.context().store
    before = store.load()
    extra = private(p.root / SUBJECTS[1] / "future-profile")
    p.data["accounts"][1]["resources"]["profile_directory"] = pin(extra, "directory")
    put(p.manifest, p.data)
    after = store.load()
    assert after[SUBJECTS[1]].extends(before[SUBJECTS[1]])
    old = Path(p.data["accounts"][1]["resources"]["storage_config"]["path"])
    old.rename(old.with_suffix(".old"))
    put(old, {"database": "fresh-not-permitted"})
    p.data["accounts"][1]["resources"]["storage_config"] = pin(old, "file", digest=True)
    put(p.manifest, p.data)
    with pytest.raises(bindings.ExistingBindingError):
        store.load()


def test_partial_manifest_migration_marks_binding_ready_not_modules_complete(inputs, tmp_path):
    # Exercise migration on sparse manifest with its *original* static config;
    # this is a separate fixture from already-migrated runtime accounts.
    import migrate_accounts

    source, destination, _ = inputs
    config = json.loads(source.read_bytes())
    store = retained_fixture(tmp_path / "retained", config)
    data = json.loads(store.path.read_bytes())
    second = data["accounts"][1]
    second["modules"] = {
        "storage": {"state": "bound", "enabled": True},
        **{
            name: {"state": "pending", "enabled": False}
            for name in ("recording", "gateway", "extraction")
        },
    }
    second["resources"] = {"storage_config": second["resources"]["storage_config"]}
    for key in ("gateway_url", "consumer", "journal_namespace"):
        second.pop(key)
    put(source, config)
    put(store.path, data)
    migrate_accounts.migrate(
        source,
        destination,
        admin_subjects=[SUBJECTS[1]],
        stage=True,
        existing_bindings_source=store.path,
    )
    result = m.AccountDirectory(
        destination / migrate_accounts.IDENTITIES / migrate_accounts.ACCOUNTS
    )
    assert all(result.runtime_status(s) == ("active", "ready") for s in SUBJECTS)


def test_new_old_dispatch_uses_real_existing_cli(partial, wiring):
    p = partial
    cfg, mapped, slot, events = wiring
    ctx = p.context()

    def resolve(binding, check):
        check()
        return MappedWork(
            p.argv("recording", binding.subject),
            lambda: p.context().probe(binding),
            mapped_extraction.bind_tick(p.argv("extraction", binding.subject)),
            ctx.modules(binding),
        )

    mapped = replace(mapped, existing=ExistingRuntime(ctx.store, resolve))
    # The fresh backend is synthetic here; the two old subprocesses are real.
    mapped.backend.verify_ready.return_value = MappedWork(
        (sys.executable,), lambda: Readiness.DISABLED, lambda *_: False
    )
    before = snapshot(p.root)
    result = Runtime(cfg, slot, mapped=mapped).run(serve=False, stop=Event(), report=lambda _: None)
    assert result.status == "done" and result.recording == "idle"
    assert result.recording_lane == SUBJECTS[0]
    assert result.modules[SUBJECTS[1]]["recording"] == {"binding": "pending", "policy": "disabled"}
    assert events.count("prepare") == 1 and mapped.backend.call_count == 1
    assert FairSlot(slot, ()).pending() is None
    assert snapshot(p.root) == before
    for subject in SUBJECTS:
        assert not (cfg.inventory.managed_runtime_resources_directory / subject).exists()


def test_production_cli_requires_real_mapped_posture(partial):
    p = partial
    command = (*p.argv("verify", SUBJECTS[0]), "--mapped")
    result = subprocess.run(command, capture_output=True, text=True, env={}, timeout=15)
    assert result.returncode == 1 and result.stdout == '{"status":"unavailable"}\n'
    assert result.stderr == ""


def test_remote_resolver_uses_real_helper_cli_not_protocol_mock(partial, monkeypatch):
    monkeypatch.syspath_prepend(str(HERE))  # Lazy host backend import, also in isolated runs.
    p = partial
    import hashlib

    class View:
        static_subjects = frozenset(SUBJECTS)
        binding = SimpleNamespace(
            api_config_sha256=hashlib.sha256(p.config.read_bytes()).hexdigest()
        )

        def __call__(self):
            return None  # Local fixture substitutes only the target namespace/API attestation.

    accounts = m.RemoteAccounts(p.manifest, View())
    monkeypatch.setattr(accounts, "argv", p.argv)
    retained = ExistingRuntime(accounts, accounts.resolve)
    loaded = accounts.load()  # Real bounded helper exchange and protected catalog loader.
    before = snapshot(p.root)
    work = retained.resolve(loaded[SUBJECTS[0]], lambda: None)
    assert work.recording_probe() is Readiness.READY
    assert mapped_recording.call_lane(work.recording_argv, permit=lambda: True) == "idle"
    assert work.extraction_tick(Event(), lambda: True) is False
    other = retained.resolve(loaded[SUBJECTS[1]], lambda: None)
    assert other.recording_probe() is Readiness.DISABLED
    assert other.extraction_tick(Event(), lambda: True) is False
    assert snapshot(p.root) == before


def test_append_between_preflight_and_grant_is_unknown(partial):
    p = partial

    def permit():
        with sqlite3.connect(p.spool / "intake.sqlite3") as db:
            db.execute(
                "INSERT INTO jobs(seq,id,collection_channel_id,digest,size,kind,media,"
                "started_at,state) "
                "VALUES(1,'synthetic','fixture','opaque',1,'audio','audio/wav','synthetic','queued')"
            )
        return True

    assert mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=permit) == "unknown"
    with sqlite3.connect(p.spool / "intake.sqlite3") as db:
        assert db.execute("SELECT attempts,state FROM jobs").fetchall() == [(0, "queued")]


@pytest.mark.parametrize(
    "fault", ["manifest-public", "manifest-secret", "storage-pin", "api-hash", "module-omitted"]
)
def test_cli_closed_errors_never_echo_private_config(partial, fault):
    p = partial
    if fault == "manifest-public":
        p.manifest.chmod(0o644)
    elif fault == "manifest-secret":
        p.data["accounts"][0]["secret"] = "test-secret-never-echo"
        put(p.manifest, p.data)
    elif fault == "storage-pin":
        p.data["accounts"][1]["resources"]["storage_config"]["inode"] += 1
        put(p.manifest, p.data)
    elif fault == "api-hash":
        p.data["accounts"][0]["api_sha256"] = "f" * 64
        put(p.manifest, p.data)
    else:
        del p.data["accounts"][1]["modules"]["recording"]
        put(p.manifest, p.data)
    result = cli(p, "verify", SUBJECTS[1])
    assert result.returncode == 1 and result.stderr == ""
    assert result.stdout == '{"status":"unavailable"}\n'


@pytest.mark.parametrize("source", ["account", "global"])
def test_sparse_module_disable_requires_explicit_authoritative_policy(partial, source):
    p = partial
    p.data["accounts"][1]["modules"]["recording"]["enabled"] = None
    put(p.manifest, p.data)
    target = p.policy / ("global.json" if source == "global" else f"account-{SUBJECTS[1]}.json")
    put(target, {"version": 1, "modules": {"recording_upload": {"enabled": False, "revision": 1}}})
    result = cli(p, "verify", SUBJECTS[1])
    assert result.returncode == 0
    assert json.loads(result.stdout)["readiness"] == "disabled"
    assert not (p.root / SUBJECTS[1] / "old-upload-spool").exists()


def test_enabled_unprepared_old_module_blocks_slot_but_never_fresh_provisions(partial, wiring):
    p = partial
    cfg, mapped, slot, events = wiring
    p.data["accounts"][1]["modules"]["recording"]["enabled"] = True
    put(p.manifest, p.data)
    put(
        p.policy / f"account-{SUBJECTS[1]}.json",
        {
            "version": 1,
            "modules": {"recording_upload": {"enabled": True, "revision": 1}},
        },
    )
    ctx = p.context()

    def resolve(binding, check):
        check()
        return MappedWork(
            p.argv("recording", binding.subject),
            lambda: ctx.probe(binding),
            mapped_extraction.bind_tick(p.argv("extraction", binding.subject)),
            ctx.modules(binding),
        )

    mapped = replace(mapped, existing=ExistingRuntime(ctx.store, resolve))
    mapped.backend.verify_ready.return_value = MappedWork(
        (sys.executable,),
        lambda: Readiness.DISABLED,
        lambda *_: False,
    )
    result = Runtime(cfg, slot, mapped=mapped).run(serve=False, stop=Event(), report=lambda _: None)
    assert result.status == "degraded" and result.recording == "refresh_unavailable"
    assert result.modules[SUBJECTS[1]]["recording"] == {"binding": "pending", "policy": "enabled"}
    assert events.count("prepare") == 1 and mapped.backend.call_count == 1
    for subject in SUBJECTS:
        assert not (cfg.inventory.managed_runtime_resources_directory / subject).exists()


def test_incremental_recording_config_then_spool_preserves_storage_identity(partial):
    from ear_adapter.recording_intake import RecordingIntake

    p = partial
    before = p.context().store.load()[SUBJECTS[1]]
    entry = p.data["accounts"][1]
    root = p.root / SUBJECTS[1]
    spool = root / "incremental-spool"
    config = root / "recording.json"
    put(config, {"storage_url": entry["storage_url"], "spool_root": str(spool)})
    entry["resources"]["recording_config"] = pin(config, "file", digest=True)
    put(p.manifest, p.data)
    pending = p.context().store.load()[SUBJECTS[1]]
    assert pending.extends(before) and pending.module("recording").state == "pending"
    assert not spool.exists()  # A pinned config is not permission to mkdir/rearm.

    # Explicit fixture preparation simulates a separately authorized module
    # addition, not fresh-account provisioning. The Storage binding is untouched.
    private(spool)
    RecordingIntake(spool).arm_new_uploads()
    (spool / "intake.sqlite3").chmod(0o600)
    (spool / "worker.lock").write_bytes(b"")
    (spool / "worker.lock").chmod(0o600)
    entry["resources"].update(
        {
            "spool": pin(spool, "directory"),
            "spool_db": pin(spool / "intake.sqlite3", "file"),
            "spool_blobs": pin(spool / "blobs", "directory"),
            "spool_lock": pin(spool / "worker.lock", "file"),
        }
    )
    entry["recording_cutoff"] = 0
    entry["modules"]["recording"] = {"state": "bound", "enabled": True}
    config_data = json.loads(p.config.read_bytes())
    config_data["accounts"][1].update(
        recording_intake_root=str(spool), recording_intake_owner=SUBJECTS[1]
    )
    settings = MultiuserSettings.model_validate(config_data)
    entry["api_sha256"] = bindings.account_digest(settings.accounts[1])
    put(p.config, config_data)
    put(p.manifest, p.data)
    put(
        p.policy / f"account-{SUBJECTS[1]}.json",
        {
            "version": 1,
            "modules": {"recording_upload": {"enabled": True, "revision": 1}},
        },
    )
    current = p.context().store.load()[SUBJECTS[1]]
    assert current.extends(pending)
    assert current.resources["storage_config"] == before.resources["storage_config"]
    untouched = snapshot(root)
    assert (
        mapped_recording.call_lane(p.argv("recording", SUBJECTS[1]), permit=lambda: True) == "idle"
    )
    assert snapshot(root) == untouched


@pytest.fixture
def queued(partial):
    """Protected retained config + real stock CLI, synthetic loopback Storage/WAV/model.

    All edits below construct a fixture BEFORE it is bound; the executor must not
    rewrite any of these configs/URLs/identities at run time.
    """
    import hashlib

    from ear_adapter.recording_intake import RecordingIntake
    from ear_api.account_module_controls import AccountModuleControls
    from ear_api.module_manifests import discover_installed_modules

    p = partial
    entry = p.data["accounts"][0]
    root = p.root / SUBJECTS[0]
    scratch, policy = (private(root / name) for name in ("old-scratch", "old-worker-policy"))
    recognizer = root / "synthetic-recognizer.py"
    recognizer.write_text(MODEL)
    recognizer.chmod(0o600)
    with Publisher("0" * 43).serve() as publisher:
        # Rebind only disposable fixture origins to the allocated loopback port.
        config = json.loads(p.config.read_bytes())
        config["accounts"][0]["storage_url"] = publisher.origin
        entry["storage_url"] = publisher.origin
        entry["api_sha256"] = bindings.account_digest(
            MultiuserSettings.model_validate(config).accounts[0]
        )
        put(p.config, config)
        recording = Path(entry["resources"]["recording_config"]["path"])
        put(
            recording,
            {
                "spool_root": str(p.spool),
                "scratch_dir": str(scratch),
                "module_state_dir": str(policy),
                "offline_isolated": True,
                "adapter_version": "ear-native/0.1.0+retained-fixture",
                "storage_url": publisher.origin,
                "storage_token": publisher.token,
                "launcher_argv": [sys.executable, "-I", "-B", str(recognizer)],
                "ffmpeg_path": sys.executable,
                "ffprobe_path": sys.executable,
            },
        )
        entry["resources"]["recording_config"] = pin(recording, "file", digest=True)
        extraction = Path(entry["resources"]["extraction_config"]["path"])
        data = json.loads(extraction.read_bytes())
        data["storage_url"] = publisher.origin
        put(extraction, data)
        entry["resources"]["extraction_config"] = pin(extraction, "file", digest=True)
        identity = Path(entry["resources"]["extraction_identity"]["path"])
        put(
            identity,
            {
                "binding": hashlib.sha256(
                    json.dumps(
                        [
                            "extraction",
                            entry["consumer"],
                            entry["journal_namespace"],
                            publisher.origin,
                        ]
                    ).encode()
                ).hexdigest()
            },
        )
        entry["resources"]["extraction_identity"] = pin(identity, "file", digest=True)
        put(p.manifest, p.data)
        p.lane = Lane(
            root,
            AccountModuleControls(p.policy, SUBJECTS[0], discover_installed_modules()),
            RecordingIntake(p.spool),
            publisher,
        )
        p.publisher, p.scratch, p.worker_policy = publisher, scratch, policy
        p.recognizer, p.recording_config = recognizer, recording
        yield p


def test_completed_postcutoff_audio_is_idle_without_stock_or_replay(partial):
    p = partial
    with sqlite3.connect(p.spool / "intake.sqlite3") as db:
        db.execute(
            "INSERT INTO jobs(seq,id,collection_channel_id,digest,size,kind,media,"
            "started_at,state,attempts) "
            "VALUES(1,'already-published','fixture','opaque',1,'audio',"
            "'audio/wav','synthetic','succeeded',1)"
        )
    before = snapshot(p.root)
    assert json.loads(cli(p, "verify", SUBJECTS[0]).stdout)["readiness"] == "ready"
    assert (
        mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=lambda: True) == "idle"
    )
    assert snapshot(p.root) == before  # Even an incomplete native config needs no execution.


def test_real_stock_queued_single_publish_retains_cutoff_publisher_and_history(queued):
    p = queued
    historical = p.lane.job(101)
    # Establish a nonzero historical boundary in this disposable fixture only.
    with sqlite3.connect(p.spool / "intake.sqlite3") as db:
        db.execute("UPDATE audio_cutover SET skip_through=1")
    p.data["accounts"][0]["recording_cutoff"] = 1
    put(p.manifest, p.data)
    first, second = p.lane.job(102), p.lane.job(202)
    before = snapshot(p.root)
    assert json.loads(cli(p, "verify", SUBJECTS[0]).stdout)["readiness"] == "ready"
    assert p.publisher.requests == []

    def permit():
        # Same re-probe the outer runtime performs; no stock lock yet.
        ctx = p.context()
        assert ctx.probe(ctx.bindings[SUBJECTS[0]]) is Readiness.READY
        return True

    command = p.argv("recording", SUBJECTS[0])
    assert mapped_recording.call_lane(command, permit=permit) == "published"
    assert (p.lane.state(first), p.lane.attempts(first)) == ("succeeded", 1)
    assert (p.lane.state(second), p.lane.attempts(second)) == ("queued", 0)
    assert p.publisher.texts() == {"synthetic 102"}
    # A completed post-cutoff job must not block the next queued item.
    assert mapped_recording.call_lane(command, permit=permit) == "published"
    assert mapped_recording.call_lane(command, permit=permit) == "idle"
    assert (p.lane.state(historical), p.lane.attempts(historical)) == ("queued", 0)
    assert p.lane.attempts(first) == p.lane.attempts(second) == 1
    assert p.publisher.texts() == {"synthetic 102", "synthetic 202"}
    assert [op for op, _ in p.publisher.requests] == ["identity", "write", "identity", "write"]
    with sqlite3.connect(p.spool / "intake.sqlite3") as db:
        assert db.execute("SELECT skip_through FROM audio_cutover").fetchall() == [(1,)]
    after = snapshot(p.root)
    for path, original in before.items():
        if path != str(p.spool / "intake.sqlite3"):
            assert after[path] == original
    assert after.keys() - before.keys() == {str(p.worker_policy / "module-center-state.json")}
    projection = json.loads((p.worker_policy / "module-center-state.json").read_bytes())
    assert projection["version"] == 3 and projection["recording_upload_enabled"] is True


@pytest.mark.parametrize(
    ("state", "error"),
    [
        ("processing", None),
        ("committing", None),
        ("blocked", "commit_unknown"),
        ("unknown", None),
        ("queued", "interrupted"),
        ("failed", "commit_unknown"),
    ],
)
def test_uncertain_spool_never_starts_stock_recovers_or_becomes_idle(queued, state, error):
    p = queued
    job = p.lane.job(101)
    with sqlite3.connect(p.spool / "intake.sqlite3") as db:
        db.execute("UPDATE jobs SET state=?,error=?,attempts=2 WHERE id=?", (state, error, job))
    before = snapshot(p.root)
    assert json.loads(cli(p, "verify", SUBJECTS[0]).stdout)["readiness"] == "unknown"
    assert (
        mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=lambda: True)
        == "unknown"
    )
    assert snapshot(p.root) == before and p.publisher.requests == []


@pytest.mark.parametrize("veto", ["lifecycle", "policy", "host", "stop"])
def test_queued_native_gate_disable_and_stop_do_not_claim(queued, veto):
    p = queued
    job = p.lane.job(101)
    stop = Event()

    def at_identity():
        if veto == "lifecycle":
            p.env.directory.disable(p.env.admin, subject=SUBJECTS[0], expected_revision=1)
        elif veto == "policy":
            put(
                p.policy / f"account-{SUBJECTS[0]}.json",
                {
                    "version": 1,
                    "modules": {"recording_upload": {"enabled": False, "revision": 2}},
                },
            )
        elif veto == "stop":
            stop.set()

    p.publisher.at_identity = at_identity
    if veto == "stop":
        ctx = p.context()
        result = ctx.recording(ctx.bindings[SUBJECTS[0]], lambda: True, stop.is_set)
    else:
        result = mapped_recording.call_lane(
            p.argv("recording", SUBJECTS[0]), permit=lambda: veto != "host"
        )
    assert result == "refused"
    assert (p.lane.state(job), p.lane.attempts(job)) == ("queued", 0)
    assert p.publisher.requests == ([] if veto == "host" else [("identity", "")])


@pytest.mark.parametrize(
    "fault",
    [
        "scratch-missing",
        "policy-missing",
        "authority-alias",
        "spool-alias",
        "config-drift",
        "mapped",
    ],
)
def test_queued_exact_paths_fail_closed_without_mount_or_config_fallback(queued, fault):
    p = queued
    p.lane.job(101)
    if fault == "scratch-missing":
        p.scratch.rmdir()
    elif fault == "policy-missing":
        p.worker_policy.rmdir()
    elif fault in {"authority-alias", "spool-alias", "config-drift"}:
        data = json.loads(p.recording_config.read_bytes())
        if fault == "authority-alias":
            data["module_state_dir"] = str(p.policy)
        elif fault == "spool-alias":
            data["scratch_dir"] = str(p.spool)
        else:
            data["launcher_argv"] = ["/bin/false"]
        put(p.recording_config, data)
        if fault != "config-drift":
            p.data["accounts"][0]["resources"]["recording_config"] = pin(
                p.recording_config, "file", digest=True
            )
            put(p.manifest, p.data)
    before = snapshot(p.root)
    if fault == "mapped":
        ctx = m.Context(p.config, p.manifest, p.directory, p.policy, mapped=True)
        assert ctx.probe(ctx.bindings[SUBJECTS[0]]) is Readiness.UNKNOWN
        with pytest.raises(ValueError):
            ctx.recording(ctx.bindings[SUBJECTS[0]], lambda: True)
    else:
        assert (
            mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=lambda: True)
            == "unknown"
        )
    assert snapshot(p.root) == before and p.publisher.requests == []


@pytest.mark.parametrize("outcome", ["published", "commit_unknown", "claimed", "lost"])
def test_outer_runtime_reprobes_and_keeps_uncertain_stock_slot(queued, wiring, outcome):
    p = queued
    cfg, mapped, slot, _ = wiring
    p.lane.job(101)
    if outcome == "commit_unknown":
        p.publisher.lost_receipt = True
    elif outcome == "claimed":
        # Real recognizer child fails; stock reports claimed, NOT published.
        p.recognizer.write_text("raise SystemExit(1)\n")
    elif outcome == "lost":
        p.recognizer.write_text(
            "import os, pathlib, signal\n"
            "parent = os.getppid()\n"
            "assert b'--scheduled-once' in pathlib.Path(f'/proc/{parent}/cmdline').read_bytes()\n"
            "os.kill(parent, signal.SIGKILL)\n"
        )
    ctx = p.context()

    def resolve(binding, check):
        check()
        return MappedWork(
            p.argv("recording", binding.subject),
            lambda: p.context().probe(binding),
            mapped_extraction.bind_tick(p.argv("extraction", binding.subject)),
            ctx.modules(binding),
        )

    mapped = replace(mapped, existing=ExistingRuntime(ctx.store, resolve))
    mapped.backend.verify_ready.return_value = MappedWork(
        (sys.executable,), lambda: Readiness.DISABLED, lambda *_: False
    )
    result = Runtime(cfg, slot, mapped=mapped).run(serve=False, stop=Event(), report=lambda _: None)
    assert result.recording == ("unknown" if outcome in {"claimed", "lost"} else outcome)
    assert result.recording_lane == SUBJECTS[0]
    assert (FairSlot(slot, ()).pending() is not None) == (outcome != "published")
    if outcome == "commit_unknown":
        before = list(p.publisher.requests)
        assert (
            mapped_recording.call_lane(p.argv("recording", SUBJECTS[0]), permit=lambda: True)
            == "unknown"
        )
        assert p.publisher.requests == before  # No duplicate publish/recovery after lost receipt.


def test_existing_actual_grant_write_flush_use_same_directory_inode(queued, monkeypatch):
    p = queued
    p.lane.job(101)
    original_popen = subprocess.Popen
    observed = []

    def writable():
        fd = os.open(p.directory.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            assert exc.errno == errno.EAGAIN
            return False
        finally:
            os.close(fd)

    class Pipe:
        def __init__(self, inner):
            self.inner, self.granted = inner, False

        def write(self, data):
            if data == b"grant\n":
                assert not writable()
                observed.append("write")
                self.granted = True
            else:
                assert writable()
                # Exact config, not a fresh URL/credential/publisher substitution.
                assert json.loads(bytes(data)) == json.loads(p.recording_config.read_bytes())
            return self.inner.write(data)

        def flush(self):
            if self.granted:
                assert not writable()
                observed.append("flush")
            return self.inner.flush()

        def close(self):
            return self.inner.close()

    def popen(command, **kwargs):
        assert command == [
            sys.executable,
            "-I",
            "-B",
            str(Path(sys.executable).with_name("ear-native-worker")),
            "--scheduled-once",
        ]
        assert kwargs["env"] == {} and kwargs["start_new_session"] is True
        assert kwargs["bufsize"] == 0
        child = original_popen(command, **kwargs)

        class Observed:
            def __enter__(self):
                running = child.__enter__()
                return SimpleNamespace(
                    stdin=Pipe(running.stdin), stdout=running.stdout, wait=running.wait
                )

            def __exit__(self, *exc):
                return child.__exit__(*exc)

        return Observed()

    def permit():
        assert writable()
        observed.append("host")
        return True

    def at_identity():
        assert writable()  # No lifecycle lock across HTTP preflight.
        observed.append("identity")

    def at_write():
        assert writable()  # No lifecycle lock across publish/inference either.
        observed.append("publish")
        p.env.directory.disable(p.env.admin, subject=SUBJECTS[0], expected_revision=1)

    monkeypatch.setattr(
        recording_slot,
        "subprocess",
        SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL),
    )
    p.publisher.at_identity, p.publisher.at_write = at_identity, at_write
    ctx = p.context()
    assert ctx.recording(ctx.bindings[SUBJECTS[0]], permit) == "published"
    assert observed == ["host", "identity", "write", "flush", "publish"]
    assert writable()
    assert p.env.directory.runtime_status(SUBJECTS[0])[0] == "disabled"


def test_native_preflight_drift_to_unknown_withholds_grant_and_holds_slot(queued, wiring):
    p = queued
    cfg, mapped, slot, _ = wiring
    job = p.lane.job(101)

    def at_identity():
        # A synthetic conflicting writer during preflight: no claim may follow.
        with sqlite3.connect(p.spool / "intake.sqlite3") as db:
            db.execute("UPDATE jobs SET state='committing' WHERE id=?", (job,))

    p.publisher.at_identity = at_identity
    ctx = p.context()

    def resolve(binding, check):
        check()
        return MappedWork(
            p.argv("recording", binding.subject),
            lambda: p.context().probe(binding),
            lambda *_: False,
        )

    mapped = replace(mapped, existing=ExistingRuntime(ctx.store, resolve))
    mapped.backend.verify_ready.return_value = MappedWork(
        (sys.executable,), lambda: Readiness.DISABLED, lambda *_: False
    )
    result = Runtime(cfg, slot, mapped=mapped).run(serve=False, stop=Event(), report=lambda _: None)
    assert result.recording == "unknown"
    assert FairSlot(slot, ()).pending() is not None
    assert (p.lane.state(job), p.lane.attempts(job)) == ("committing", 0)
    assert p.publisher.requests == [("identity", "")]


def test_original_worker_lock_handoff_contention_remains_unknown(queued, monkeypatch):
    p = queued
    job = p.lane.job(101)
    run_stock = mapped_recording._worker

    def contested(executable, frame, grant):
        # Inject only the competing kernel lock; still execute the real stock CLI.
        with (p.spool / "worker.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return run_stock(executable, frame, grant)

    monkeypatch.setattr(mapped_recording, "_worker", contested)
    ctx = p.context()
    assert ctx.recording(ctx.bindings[SUBJECTS[0]], lambda: True) == "unknown"
    assert (p.lane.state(job), p.lane.attempts(job)) == ("queued", 0)
    assert p.publisher.requests == []


def _remote(p, monkeypatch):
    import hashlib

    monkeypatch.syspath_prepend(str(HERE))

    class View:
        static_subjects = frozenset(SUBJECTS)
        binding = SimpleNamespace(
            api_config_sha256=hashlib.sha256(p.config.read_bytes()).hexdigest()
        )

        def __call__(self):
            pass  # Only API/namespace attestation is synthetic; helper CLI is real.

    accounts = m.RemoteAccounts(p.manifest, View())
    monkeypatch.setattr(accounts, "argv", p.argv)
    return accounts


def test_second_full_account_incremental_over_old_wire_budget_stays_available(partial, monkeypatch):
    p = partial
    store = retained_fixture(p.root / ("long-" + "x" * 90), p.env.config)
    document = json.loads(store.path.read_bytes())
    for entry in document["accounts"]:
        entry["modules"] = {
            name: {"state": "bound", "enabled": name == "storage"}
            for name in bindings._MODULE_ROLES
        }
        entry["recording_cutoff"] = 0
        spool = Path(entry["resources"]["spool"]["path"])
        (spool / "worker.lock").write_bytes(b"")
        (spool / "worker.lock").chmod(0o600)
        entry["resources"].update(
            spool_lock=pin(spool / "worker.lock", "file"),
            spool_blobs=pin(spool / "blobs", "directory"),
        )
    put(p.config, json.loads(json.dumps(p.env.config, default=str)))
    full = document["accounts"][1]
    document["accounts"][1] = full | {
        "resources": {"storage_config": full["resources"]["storage_config"]},
        "modules": {
            name: {
                "state": "bound" if name == "storage" else "pending",
                "enabled": name == "storage",
            }
            for name in bindings._MODULE_ROLES
        },
    }
    put(p.manifest, document)
    accounts = _remote(p, monkeypatch)
    before = accounts.load()
    document["accounts"][1] = full
    put(p.manifest, document)
    ctx = p.context()
    old_reply = {
        "version": 1,
        "api_sha256": accounts.view.binding.api_config_sha256,
        "accounts": [b.model_dump(mode="json") for b in ctx.bindings.values()],
    }
    assert len((json.dumps(old_reply, separators=(",", ":")) + "\n").encode()) > 8192
    after = accounts.load()
    assert set(after) == set(SUBJECTS)
    assert all(after[s].extends(before[s]) for s in SUBJECTS)
    assert after[SUBJECTS[0]] == before[SUBJECTS[0]]
    assert all(len(b.resources) == 12 for b in after.values())
    result = cli(p, "catalog")
    assert result.returncode == 0 and result.stderr == ""
    assert len(result.stdout.encode()) <= 8192
    assert str(p.root) not in result.stdout
    for binding in after.values():
        work = accounts.resolve(binding, lambda: None)
        assert work.recording_probe() is Readiness.DISABLED
    # Removing even a disabled household is not an empty/usable catalog.
    document["accounts"].pop()
    put(p.manifest, document)
    with pytest.raises(UnknownOutcome):
        accounts.load()
    assert accounts.previous == after


@pytest.mark.parametrize("fault", ["oversize", "empty", "missing", "duplicate", "v1", "path"])
def test_bad_catalog_never_becomes_empty_or_replaces_previous(partial, monkeypatch, fault):
    p = partial
    accounts = _remote(p, monkeypatch)
    previous = accounts.load()
    reply = json.loads(cli(p, "catalog").stdout)
    if fault == "oversize":
        reply["accounts"][1]["gateway_url"] = "http://" + "x" * 8192
    elif fault == "empty":
        reply["accounts"] = []
    elif fault == "missing":
        reply["accounts"].pop()
    elif fault == "duplicate":
        reply["accounts"][1] = reply["accounts"][0]
    elif fault == "v1":
        reply["version"] = 1
    else:
        reply["accounts"][0]["resources"]["spool"] = "/private/not-a-digest"
    # Inject only the corrupt response; the earlier valid catalog was fetched
    # through the real subprocess and bounded helper reader.
    with monkeypatch.context() as patch:
        patch.setattr(m, "_helper_exchange", lambda *_: reply)
        with pytest.raises(ValueError):
            accounts.load()
    assert accounts.previous == previous
    assert accounts.load() == previous


@pytest.mark.parametrize("field", ["resources", "identities", "bound", "fingerprint"])
def test_opaque_catalog_retains_extension_and_drift_checks(partial, monkeypatch, field):
    accounts = _remote(partial, monkeypatch)
    previous = accounts.load()
    old = previous[SUBJECTS[0]]
    data = old.model_dump(mode="json")
    if field == "resources":
        data[field]["storage_config"] = "f" * 64
    elif field == "identities":
        data[field]["consumer"] = "f" * 64
    elif field == "bound":
        data[field].remove("recording")
    else:
        data[field] = "f" * 64  # Policy-only change is legal but invalidates old work.
    new = bindings.CatalogBinding.model_validate(data)
    assert new != old
    assert new.extends(old) is (field == "fingerprint")


def test_native_alias_keeps_original_config_and_publisher_url(queued):
    from test_existing_accounts import SyntheticIdentityStorage

    p = queued
    entry = p.data["accounts"][0]
    config = json.loads(p.config.read_bytes())
    config["accounts"][0]["storage_url"] = "http://api-old-a.invalid:8000"
    account = MultiuserSettings.model_validate(config).accounts[0]
    entry.update(
        storage_url=account.storage_url,
        storage_urls={
            "api": account.storage_url,
            "native": p.publisher.origin,
            "extraction": p.publisher.origin,
        },
        api_sha256=bindings.account_digest(account),
    )
    put(p.config, config)
    put(p.manifest, p.data)
    binding = bindings.ExistingBinding.model_validate(entry)
    extraction = json.loads(Path(binding.resources["extraction_config"].path).read_bytes())
    api_token = next(
        b.storage_token.get_secret_value() for b in account.bindings if b.role == "user"
    )
    peer = SyntheticIdentityStorage(
        {api_token: "api", p.publisher.token: "adapter", extraction["storage_token"]: "extraction"}
    )
    peer.memory = p.publisher.store._storage
    proof = bindings.SameStorageProof(
        bindings.CatalogBinding.from_binding(binding).fingerprint, peer.transport
    )
    ctx = m.Context(
        p.config, p.manifest, p.directory, p.policy, same_storage={binding.subject: proof}
    )
    before_config = p.recording_config.read_bytes()
    identity_path = Path(binding.resources["extraction_identity"].path)
    before_identity = identity_path.read_bytes()
    frame, settings, _, _ = ctx.native(binding)
    assert settings.storage_url == p.publisher.origin != binding.storage_url
    assert json.loads(frame) == json.loads(before_config)
    assert p.recording_config.read_bytes() == before_config
    assert identity_path.read_bytes() == before_identity
    with pytest.raises(bindings.ExistingBindingError):
        p.context()  # No default transport/assertion from CLI or production config.
    with pytest.raises(ValueError):
        m.Context(
            p.config,
            p.manifest,
            p.directory,
            p.policy,
            mapped=True,
            same_storage={binding.subject: proof},
        )
    assert p.publisher.requests == []  # Preflight never initializes Publisher.
    job = p.lane.job(102)
    assert ctx.recording(binding, lambda: True) == "published"
    assert (p.lane.state(job), p.lane.attempts(job)) == ("succeeded", 1)
    assert p.publisher.texts() == {"synthetic 102"}
    assert p.recording_config.read_bytes() == before_config
    assert identity_path.read_bytes() == before_identity
    requests = list(p.publisher.requests)
    peer.credentials.clear()
    with pytest.raises(bindings.ExistingBindingError):
        ctx.native(binding)
    assert p.publisher.requests == requests


@pytest.mark.parametrize("role", ["native", "extraction"])
def test_remote_catalog_checks_collisions_on_every_role(partial, monkeypatch, role):
    p = partial
    remote = _remote(p, monkeypatch)
    entries = p.context().bindings
    first, second = (bindings.CatalogBinding.from_binding(entries[s]) for s in SUBJECTS)
    data = first.model_dump(mode="json")
    data["storage_urls"] = first.role_storage_urls | {role: second.storage_url}
    first = bindings.CatalogBinding.model_validate(data)
    import hashlib

    reply = {
        "version": 2,
        "api_sha256": hashlib.sha256(p.config.read_bytes()).hexdigest(),
        "accounts": [first.model_dump(mode="json"), second.model_dump(mode="json")],
    }
    monkeypatch.setattr(m, "_helper_exchange", lambda *_: reply)
    with pytest.raises(ValueError):
        remote.load()
    assert remote.previous == {}
