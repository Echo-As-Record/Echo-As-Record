"""Two retained synthetic households plus a fresh third; no target services/models."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_directory import AccountDirectory
from ear_api.managed_accounts_http import ACCOUNT_RUNTIME
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from fastapi.testclient import TestClient

from modules.core.api.tests.test_dynamic_accounts import C
from modules.core.api.tests.test_multiuser import KEY_A, KEY_B, auth

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import existing_accounts as existing
    import managed_runtime as runtime
    import migrate_accounts as migration
    from fair_slot import FairSlot, Readiness
    from test_mapped_runtime import wiring as wiring
    from test_migrate_accounts import ORIGIN
    from test_migrate_accounts import inputs as inputs
    from test_provision_layout_backend import env as env
    from test_provision_layout_backend import split as split
finally:
    sys.path.pop(0)

SUBJECTS = ("preview-a", "preview-b")


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def refused(*args, **kwargs):
        pytest.fail("unexpected external request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refused)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refused)


def put(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def pin(path, kind, *, digest=False):
    info = path.stat()
    return {
        "path": str(path),
        "kind": kind,
        "device": info.st_dev,
        "inode": info.st_ino,
        "uid": info.st_uid,
        "gid": info.st_gid,
        "mode": info.st_mode & 0o777,
        **({"sha256": hashlib.sha256(path.read_bytes()).hexdigest()} if digest else {}),
    }


def retained_fixture(root, config):
    """All files are new test fixtures. Production loader has no adoption/pin writer."""
    entries = []
    for i, (subject, account) in enumerate(zip(SUBJECTS, config["accounts"], strict=True)):
        lane = private(root / subject)
        spool = private(lane / "old-upload-spool")
        RecordingIntake(spool).arm_new_uploads()
        (spool / "intake.sqlite3").chmod(0o600)
        state = private(lane / "old-extraction-progress")
        with sqlite3.connect(state / "progress.sqlite3") as db:
            db.execute("create table retained (sequence integer)")
            db.execute("insert into retained values (137)")
        (state / "progress.sqlite3").chmod(0o600)
        journal = lane / "old-gateway-journal.sqlite3"
        with sqlite3.connect(journal) as db:
            db.execute("create table retained (sequence integer)")
            db.execute("insert into retained values (211)")
        journal.chmod(0o600)
        profile = private(lane / "old-profile")
        put(profile / "profile.json", {"version": 1, "model": "synthetic/retained"})
        account.update(
            recording_intake_root=str(spool),
            recording_intake_owner=subject,
        )
        gateway = f"http://127.0.0.1:{19290 + i}"
        consumer, namespace = f"old.consumer.{i}", f"original-journal-{i}"
        put(
            state / "identity.json",
            {
                "binding": hashlib.sha256(
                    json.dumps(
                        [
                            "extraction",
                            consumer,
                            namespace,
                            account["storage_url"],
                        ]
                    ).encode()
                ).hexdigest()
            },
        )
        (state / "runtime.lock").write_bytes(b"")
        (state / "runtime.lock").chmod(0o600)

        put(
            lane / "recording.json",
            {
                "spool_root": str(spool),
                "storage_url": account["storage_url"],
                "storage_token": str(i) * 43,
                "adapter_version": "retained-test-publisher",
                "offline_isolated": True,
            },
        )
        put(
            lane / "extraction.json",
            {
                "module": "extraction",
                "storage_url": account["storage_url"],
                "gateway_url": gateway,
                "state_dir": str(state),
                "consumer": consumer,
                "journal_namespace": namespace,
                "storage_token": str(i + 2) * 43,
                "managed_recording_notes": {"rule_id": "unchanged-fixture-rule"},
            },
        )
        put(lane / "storage.json", {"database": f"synthetic-old-db-{i}", "publisher": "retained"})
        resources = {
            "storage_config": pin(lane / "storage.json", "file", digest=True),
            "recording_config": pin(lane / "recording.json", "file", digest=True),
            "extraction_config": pin(lane / "extraction.json", "file", digest=True),
            "spool": pin(spool, "directory"),
            "spool_db": pin(spool / "intake.sqlite3", "file"),
            "extraction_state": pin(state, "directory"),
            "extraction_identity": pin(state / "identity.json", "file", digest=True),
            "extraction_lock": pin(state / "runtime.lock", "file"),
            "gateway_journal": pin(journal, "file"),
            "profile_directory": pin(profile, "directory"),
        }
        entries.append(
            {
                "kind": "existing",
                "subject": subject,
                "storage_url": account["storage_url"],
                "gateway_url": gateway,
                "consumer": consumer,
                "journal_namespace": namespace,
                "api_sha256": "0" * 64,
                "resources": resources,
            }
        )
    settings = MultiuserSettings.model_validate(config)
    for entry, account in zip(entries, settings.accounts, strict=True):
        entry["api_sha256"] = existing.account_digest(account)
    manifest = private(root / "trusted") / "existing.json"
    put(manifest, {"version": 1, "accounts": entries})
    return existing.ExistingAccounts(manifest, settings.accounts)


def snapshot(root):
    return {
        str(p): (p.stat().st_ino, p.stat().st_mode, p.read_bytes())
        for p in root.rglob("*")
        if p.is_file()
    }


def test_binding_roundtrip_preserves_names_and_reads_no_payload(env, tmp_path, monkeypatch):
    store = retained_fixture(tmp_path / "retained", env.config)
    before = snapshot(tmp_path / "retained")
    # Loader must not open a DB, initialize a publisher, or re-arm a watermark.
    monkeypatch.setattr(sqlite3, "connect", Mock(side_effect=AssertionError("opened database")))
    monkeypatch.setattr(
        RecordingIntake, "arm_new_uploads", Mock(side_effect=AssertionError("rearm"))
    )
    loaded = store.load()
    assert set(loaded) == set(SUBJECTS)
    for i, subject in enumerate(SUBJECTS):
        binding = loaded[subject]
        assert binding.consumer == f"old.consumer.{i}"
        assert binding.journal_namespace == f"original-journal-{i}"
        assert binding.resources["gateway_journal"].path.endswith("old-gateway-journal.sqlite3")
    assert snapshot(tmp_path / "retained") == before


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "public",
        "symlink",
        "duplicate-key",
        "extra-field",
        "fresh-kind",
        "wrong-subject",
        "wrong-api",
        "wrong-url",
        "wrong-consumer",
        "wrong-namespace",
        "missing-pin",
        "inode",
        "mode",
        "config-changed",
        "cross-lane",
        "hardlink",
        "bool-version",
        "missing-state-identity",
        "missing-state-lock",
    ],
)
def test_binding_fails_closed_without_writes(env, tmp_path, fault):
    store = retained_fixture(tmp_path / "retained", env.config)
    data = json.loads(store.path.read_bytes())
    entry = data["accounts"][0]
    if fault == "missing":
        store.path.unlink()
    elif fault == "public":
        store.path.chmod(0o644)
    elif fault == "symlink":
        original = store.path.rename(store.path.with_name("original.json"))
        store.path.symlink_to(original)
    elif fault == "duplicate-key":
        store.path.write_text(
            store.path.read_text().replace('"version": 1', '"version": 1, "version": 1')
        )
    elif fault == "config-changed":
        path = Path(entry["resources"]["extraction_config"]["path"])
        path.write_bytes(path.read_bytes() + b" ")
    elif fault in {"missing-state-identity", "missing-state-lock"}:
        role = "extraction_identity" if fault.endswith("identity") else "extraction_lock"
        Path(entry["resources"][role]["path"]).unlink()
    elif fault == "hardlink":
        path = Path(entry["resources"]["gateway_journal"]["path"])
        os.link(path, path.with_name("alias.sqlite3"))
    else:
        if fault == "extra-field":
            entry["ready"] = True
        elif fault == "fresh-kind":
            entry["kind"] = "fresh"
        elif fault == "wrong-subject":
            entry["subject"] = "intruder"
        elif fault == "wrong-api":
            entry["api_sha256"] = "f" * 64
        elif fault == "wrong-url":
            entry["storage_url"] = data["accounts"][1]["storage_url"]
        elif fault == "wrong-consumer":
            entry["consumer"] = "extraction.jobs"
        elif fault == "wrong-namespace":
            entry["journal_namespace"] = entry["subject"]
        elif fault == "missing-pin":
            del entry["resources"]["spool_db"]
        elif fault == "inode":
            entry["resources"]["gateway_journal"]["inode"] += 1
        elif fault == "mode":
            entry["resources"]["spool"]["mode"] = 0o755
        elif fault == "cross-lane":
            entry["resources"]["profile_directory"] = data["accounts"][1]["resources"][
                "profile_directory"
            ]
        elif fault == "bool-version":
            data["version"] = True
        put(store.path, data)
    before = snapshot(tmp_path / "retained")
    with pytest.raises(
        existing.ExistingBindingError, match=r"^existing account binding unavailable$"
    ):
        store.load()
    assert snapshot(tmp_path / "retained") == before


@pytest.mark.parametrize("with_proof", [False, True])
def test_migration_initialization_and_http_are_real_facts(inputs, tmp_path, with_proof):
    source, destination, _ = inputs
    config = json.loads(source.read_bytes())
    retained = retained_fixture(tmp_path / "retained", config)
    put(source, config)
    before = snapshot(tmp_path / "retained")
    migration.migrate(
        source,
        destination,
        admin_subjects=[SUBJECTS[1]],
        stage=True,
        existing_bindings_source=retained.path if with_proof else None,
    )
    state = "ready" if with_proof else "uninitialized"
    directory = AccountDirectory(destination / migration.IDENTITIES / migration.ACCOUNTS)
    assert all(directory.runtime_status(s) == ("active", state) for s in SUBJECTS)
    staged = json.loads((destination / migration.CONFIG).read_bytes())
    # Enable only the test API's runtime surface; migration never fabricates fresh DTOs.
    staged.update(
        managed_runtime_directory=str(private(tmp_path / "registry")),
        managed_runtime_resources_directory=str(private(tmp_path / "fresh")),
        account_module_settings_directory=str(private(tmp_path / "policy")),
        approved_model_base_urls=["https://models.invalid/v1"],
    )
    settings = MultiuserSettings.model_validate(staged)
    # Changing frontend placeholders must not invalidate the retained Storage identity.
    assert existing.ExistingAccounts(retained.path, settings.accounts).load() == retained.load()
    with TestClient(create_multiuser_app(settings), base_url=ORIGIN) as web:
        for token in (KEY_A, KEY_B):
            headers = auth(token) | {"Origin": ORIGIN}
            for method in ("get", "post"):
                response = getattr(web, method)(
                    ACCOUNT_RUNTIME, headers=headers, **({"json": {}} if method == "post" else {})
                )
                assert response.status_code == 200 and response.json() == {"state": state}
        assert directory.pending_initializations() == ()
        assert not list(Path(staged["managed_runtime_directory"]).iterdir())
    assert snapshot(tmp_path / "retained") == before


@pytest.fixture
def retained_runtime(env, wiring, tmp_path):
    cfg, mapped, slot, events = wiring
    store = retained_fixture(tmp_path / "retained", env.config)
    for bearer in (env.static_user, env.admin):
        identity = env.directory.authenticate(bearer)
        env.directory.request_initialization(bearer)
        env.directory.finish_initialization(identity.subject, ready=True)
    launches = []
    at_gate = (
        'print(\'{"status":"at_gate"}\',flush=True); import sys; '
        'sys.stdin.buffer.read(); print(\'{"status":"idle"}\',flush=True)'
    )

    def work(subject):
        def probe():
            launches.append((subject, "probe"))
            return Readiness.READY

        def tick(stop, permit):
            assert not stop.is_set() and permit()
            launches.append((subject, "extraction"))
            return False

        return runtime.MappedWork((sys.executable, "-I", "-B", "-c", at_gate), probe, tick)

    def live(binding, check):
        check()
        assert binding == store.load()[binding.subject]
        launches.append((binding.subject, "live-proof"))
        return work(binding.subject)

    verifier = Mock(side_effect=live)
    mapped.backend.verify_ready.side_effect = lambda lane, check: work(lane.plan.subject)
    mapped = replace(mapped, existing=runtime.ExistingRuntime(store, verifier))
    return cfg, mapped, slot, events, store, launches


def test_two_existing_and_fresh_third_share_fair_dispatch_without_plans(retained_runtime, env):
    cfg, mapped, slot, events, store, launches = retained_runtime
    before = snapshot(store.path.parent.parent)
    reports = [
        runtime.Runtime(cfg, slot, mapped=mapped).run(
            serve=False,
            stop=Event(),
            report=lambda _: None,
        )
        for _ in range(3)
    ]
    assert {report.recording_lane for report in reports} == {*SUBJECTS, C}
    for report in reports:
        assert report.status == "done" and report.recording == "idle"
        assert report.prerequisites == dict.fromkeys((*SUBJECTS, C), "verified")
        assert report.extraction == dict.fromkeys((*SUBJECTS, C), "not_admitted")
    assert events.count("prepare") == events.count("services") == events.count("publish") == 1
    assert mapped.backend.call_count == 1  # ONLY the third household is fresh provisioned.
    assert {call.args[0].plan.subject for call in mapped.backend.verify_ready.call_args_list} == {C}
    for subject in SUBJECTS:
        assert (subject, "probe") in launches and (subject, "extraction") in launches
        assert not (cfg.inventory.managed_runtime_resources_directory / subject).exists()
        assert not env.target(subject).exists()
    assert snapshot(store.path.parent.parent) == before
    assert FairSlot(slot, ()).pending() is None


@pytest.mark.parametrize(
    "fault",
    ["missing-proof", "wrong-binding", "no-live-proof", "descriptor", "uninitialized", "pending"],
)
def test_existing_fault_still_unknown_and_never_fresh(retained_runtime, env, fault):
    cfg, mapped, slot, events, store, _ = retained_runtime
    if fault == "missing-proof":
        store.path.unlink()
    elif fault == "wrong-binding":
        data = json.loads(store.path.read_bytes())
        data["accounts"][0]["consumer"] = "wrong.consumer"
        put(store.path, data)
    elif fault == "no-live-proof":
        mapped.existing.verify_ready.side_effect = lambda *_: None
    elif fault == "descriptor":
        runtime.Runtime(cfg, slot, mapped=mapped).run(
            serve=False, stop=Event(), report=lambda _: None
        )
        env.target(SUBJECTS[0]).symlink_to("absent")
    else:
        with env.directory._file.locked(write=True) as fd:
            state = env.directory._read(fd)
            row = next(a for a in state.accounts if a.subject == SUBJECTS[0])
            env.directory._set_initialization(fd, state, row, fault)
    result = runtime.Runtime(cfg, slot, mapped=mapped).run(
        serve=False, stop=Event(), report=lambda _: None
    )
    assert result.status == "degraded" and result.recording == "refresh_unavailable"
    assert set(result.prerequisites) == {*SUBJECTS, C}
    assert result.prerequisites[C] == "verified"
    assert mapped.backend.call_count == 1
    assert events.count("prepare") == 1
    assert FairSlot(slot, ()).pending() is None
    assert not any(
        (cfg.inventory.managed_runtime_resources_directory / s).exists() for s in SUBJECTS
    )


@pytest.mark.parametrize("initialization", ["uninitialized", "pending", "ready"])
def test_static_view_without_resolver_never_hides_or_provisions_old_accounts(
    env, wiring, initialization
):
    cfg, mapped, slot, events = wiring
    for bearer in (env.static_user, env.admin):
        if initialization != "uninitialized":
            env.directory.request_initialization(bearer)
        if initialization == "ready":
            env.directory.finish_initialization(
                env.directory.authenticate(bearer).subject, ready=True
            )
    mapped = replace(mapped, static_subjects=lambda: frozenset(SUBJECTS))
    mapped.backend.verify_ready.return_value = runtime.MappedWork(
        (sys.executable,),
        lambda: Readiness.READY,
        lambda *_: False,
    )
    result = runtime.Runtime(cfg, slot, mapped=mapped).run(
        serve=False,
        stop=Event(),
        report=lambda _: None,
    )
    assert result.prerequisites == {C: "verified", **dict.fromkeys(SUBJECTS, "unverified")}
    assert result.recording == "refresh_unavailable"
    assert events.count("prepare") == events.count("services") == 1
    assert all(env.directory.runtime_status(s)[1] == initialization for s in SUBJECTS)


def test_live_proof_cannot_outlive_binding_or_lifecycle(retained_runtime, env):
    _, mapped, _, _, store, _ = retained_runtime
    binding = store.load()[SUBJECTS[0]]

    def check():
        if env.directory.runtime_status(binding.subject) != ("active", "ready"):
            raise runtime.Stopped

    work = mapped.existing.resolve(binding, check)
    assert work.recording_probe() is Readiness.READY
    env.directory.disable(env.admin, subject=binding.subject, expected_revision=1)
    assert work.recording_probe() is Readiness.UNKNOWN
    assert work.extraction_tick(Event(), lambda: True) is False
    other = mapped.existing.resolve(store.load()[SUBJECTS[1]], lambda: None)
    cfg = Path(binding.resources["recording_config"].path)
    cfg.write_bytes(cfg.read_bytes() + b" ")
    assert other.recording_probe() is Readiness.UNKNOWN
    assert other.extraction_tick(Event(), lambda: True) is False


def test_every_extraction_phase_rechecks_retained_evidence(retained_runtime):
    _, mapped, _, _, store, _ = retained_runtime
    binding = store.load()[SUBJECTS[0]]
    phases = []

    def tick(stop, permit):
        phases.append(permit())
        journal = Path(binding.resources["gateway_journal"].path)
        journal.rename(journal.with_suffix(".retained"))
        phases.append(permit())
        return False

    mapped.existing.verify_ready.side_effect = lambda *_: runtime.MappedWork(
        (sys.executable,),
        lambda: Readiness.READY,
        tick,
    )
    work = mapped.existing.resolve(binding, lambda: None)
    assert work.extraction_tick(Event(), lambda: True) is False
    assert phases == [True, False]


def test_fresh_and_retained_endpoint_collision_blocks_both(retained_runtime):
    cfg, mapped, slot, _, store, _ = retained_runtime
    host = runtime.Runtime(cfg, slot, mapped=mapped)
    host.run(serve=False, stop=Event(), report=lambda _: None)
    plan = cfg.inventory.managed_runtime_resources_directory / C / "plan.json"
    document = json.loads(plan.read_bytes())
    document["storage_port"] = store.load()[SUBJECTS[0]].endpoints[0][1]
    put(plan, document)
    mapped.backend.verify_ready.reset_mock()
    result = host.run(serve=False, stop=Event(), report=lambda _: None)
    assert result.prerequisites[C] == result.prerequisites[SUBJECTS[0]] == "conflict"
    assert result.recording == "refresh_unavailable"
    mapped.backend.verify_ready.assert_not_called()


def test_migration_rejects_invalid_binding_before_creating_stage(inputs, tmp_path):
    source, destination, _ = inputs
    config = json.loads(source.read_bytes())
    store = retained_fixture(tmp_path / "retained", config)
    put(source, config)
    document = json.loads(store.path.read_bytes())
    document["accounts"][0]["resources"]["spool_db"]["inode"] += 1
    put(store.path, document)
    before = snapshot(tmp_path / "retained")
    with pytest.raises(existing.ExistingBindingError):
        migration.migrate(
            source,
            destination,
            admin_subjects=[SUBJECTS[1]],
            stage=True,
            existing_bindings_source=store.path,
        )
    assert not destination.exists()
    assert snapshot(tmp_path / "retained") == before


@pytest.mark.parametrize("field", ["token", "storage_token"])
def test_operator_and_storage_identity_drift_is_not_frontend_migration(env, tmp_path, field):
    store = retained_fixture(tmp_path / "retained", env.config)
    account = env.config["accounts"][0]
    operator = next(b for b in account["bindings"] if b["role"] == "admin")
    operator[field] = "Z" * 43
    changed = MultiuserSettings.model_validate(env.config)
    with pytest.raises(existing.ExistingBindingError):
        existing.ExistingAccounts(store.path, changed.accounts).load()


def test_migration_scratch_cannot_be_nested_in_retained_worker_state(inputs, tmp_path):
    source, _, _ = inputs
    config = json.loads(source.read_bytes())
    store = retained_fixture(tmp_path / "retained", config)
    put(source, config)
    state = Path(store.load()[SUBJECTS[0]].resources["extraction_state"].path)
    before = snapshot(tmp_path / "retained")
    with pytest.raises(ValueError, match="disjoint"):
        migration.migrate(
            source,
            state / "candidate",
            admin_subjects=[SUBJECTS[1]],
            stage=True,
            existing_bindings_source=store.path,
        )
    assert not (state / "candidate").exists()
    assert snapshot(tmp_path / "retained") == before


def _catalog_frame(entries):
    """Unbounded test oracle; production must use the bounded encoder."""
    return (
        json.dumps(
            {
                "version": 2,
                "api_sha256": "0" * 64,
                "accounts": [
                    existing.CatalogBinding.from_binding(b).model_dump(mode="json")
                    for b in entries.values()
                ],
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode()


def _sized_catalog(entries, size):
    """Schema-legal long origins, not arbitrary padding or extra wire fields."""
    entries = dict(entries)
    for subject, binding in entries.items():
        for field in ("storage_url", "gateway_url"):
            missing = size - len(_catalog_frame(entries))
            if missing <= 0:
                break
            old = getattr(binding, field)
            assert old is not None
            value = old.replace("http://", "http://" + "x" * min(missing, 2048 - len(old)))
            binding = existing.ExistingBinding.model_validate(
                binding.model_dump(mode="json") | {field: value}
            )
            entries[subject] = binding
    assert len(_catalog_frame(entries)) == size
    return entries


def test_compact_catalog_two_full_capacity_bindings_omit_private_paths(env, tmp_path):
    store = retained_fixture(tmp_path / "retained", env.config)
    entries = store.load()
    expanded = {}
    for subject, binding in entries.items():
        data = binding.model_dump(mode="json")
        data["modules"] = {
            name: {"state": "bound", "enabled": True} for name in existing._MODULE_ROLES
        }
        # Maximum number of resources, long strings and large inode/identity
        # values. This is a schema/serialization test, not filesystem evidence.
        for parent in ("spool", "extraction_state"):
            data["resources"][parent]["path"] = "/" + "x" * 4000
        for role, parent, name in (
            ("spool_db", "spool", "intake.sqlite3"),
            ("spool_lock", "spool", "worker.lock"),
            ("spool_blobs", "spool", "blobs"),
            ("extraction_identity", "extraction_state", "identity.json"),
            ("extraction_lock", "extraction_state", "runtime.lock"),
        ):
            data["resources"][role] = dict(data["resources"].get(role, data["resources"][parent]))
            data["resources"][role].update(
                path=data["resources"][parent]["path"] + "/" + name,
                kind="directory" if role == "spool_blobs" else "file",
                mode=0o700 if role == "spool_blobs" else 0o600,
            )
        for role, pin_data in data["resources"].items():
            if role not in {
                "spool",
                "extraction_state",
                "spool_db",
                "spool_lock",
                "spool_blobs",
                "extraction_identity",
                "extraction_lock",
            }:
                pin_data["path"] = "/" + "z" * 4095
            pin_data.update(device=2**63, inode=2**63, uid=2**32 - 1, gid=2**32 - 1)
        data.update(consumer="c" * 128, journal_namespace="j" * 128, recording_cutoff=2**63 - 1)
        expanded[subject] = existing.ExistingBinding.model_validate(data)
    raw = existing.encode_catalog(existing.catalog_reply(expanded))
    assert len(raw) < 4096 < existing.CATALOG_REPLY_LIMIT
    assert len(expanded) == 2 and all(len(b.resources) == 12 for b in expanded.values())
    for b in expanded.values():
        assert b.consumer.encode() not in raw and b.journal_namespace.encode() not in raw
        assert all(pin.path.encode() not in raw for pin in b.resources.values())
    decoded = json.loads(raw)
    assert {a["subject"] for a in decoded["accounts"]} == set(SUBJECTS)
    for entry in decoded["accounts"]:
        remote = existing.CatalogBinding.model_validate(entry)
        assert remote.endpoints == expanded[remote.subject].endpoints


@pytest.mark.parametrize("size", [8191, 8192, 8193])
def test_catalog_exact_wire_budget_includes_newline(env, tmp_path, monkeypatch, size):
    monkeypatch.syspath_prepend(str(HERE))
    from octopus_mapped_backend import _REPLY_LIMIT, _helper_exchange

    assert existing.CATALOG_REPLY_LIMIT == _REPLY_LIMIT == 8192
    store = retained_fixture(tmp_path / "retained", env.config)
    entries = _sized_catalog(store.load(), size)
    raw = _catalog_frame(entries)
    # Exercise the *real* reader with schema-valid JSON at the wire boundary.
    argv = (
        sys.executable,
        "-I",
        "-B",
        "-c",
        "import sys;sys.stdout.buffer.write(" + repr(raw) + ")",
    )
    if size <= _REPLY_LIMIT:
        assert existing.encode_catalog(existing.catalog_reply(entries)) == raw
        assert _helper_exchange(argv, b"{}") == json.loads(raw)
    else:
        with pytest.raises(existing.ExistingBindingError):
            existing.catalog_reply(entries)
        with pytest.raises(runtime.UnknownOutcome):
            _helper_exchange(argv, b"{}")


def test_too_long_candidate_does_not_publish_or_poison_previous_manifest(env, tmp_path):
    store = retained_fixture(tmp_path / "retained", env.config)
    previous = store.load()
    before = snapshot(tmp_path / "retained")
    candidate = _sized_catalog(previous, 8193)
    path = private(tmp_path / "candidate") / "existing.json"
    put(path, {"version": 1, "accounts": [b.model_dump(mode="json") for b in candidate.values()]})
    # Use the same loader on an unpublished candidate. A rejected candidate must
    # neither advance the trusted previous snapshot nor overwrite the live file.
    original = store.path
    store.path = path
    with pytest.raises(existing.ExistingBindingError):
        store.load()
    assert store._previous == previous
    store.path = original
    assert store.load() == previous and snapshot(tmp_path / "retained") == before


def test_migration_rejects_catalog_over_budget_before_stage(inputs, tmp_path):
    source, destination, _ = inputs
    config = json.loads(source.read_bytes())
    store = retained_fixture(tmp_path / "retained", config)
    candidate = _sized_catalog(store.load(), 8193)
    path = private(tmp_path / "candidate") / "existing.json"
    put(path, {"version": 1, "accounts": [b.model_dump(mode="json") for b in candidate.values()]})
    put(source, config)
    before = snapshot(tmp_path / "retained")
    with pytest.raises(existing.ExistingBindingError):
        migration.migrate(
            source,
            destination,
            admin_subjects=[SUBJECTS[1]],
            stage=True,
            existing_bindings_source=path,
        )
    assert not destination.exists()
    assert snapshot(tmp_path / "retained") == before


@pytest.mark.parametrize("size", [8192, 8193])
def test_incremental_candidate_budget_with_verified_old_manifest(env, tmp_path, size):
    store = retained_fixture(tmp_path / "retained", env.config)
    entries = _sized_catalog(store.load(), size)
    candidate = {"version": 1, "accounts": [b.model_dump(mode="json") for b in entries.values()]}
    # Keep real file/config/API verification active at both sides of the limit.
    # These are synthetic fixtures, not operator edits to retained production data.
    for entry, account in zip(candidate["accounts"], env.config["accounts"], strict=True):
        account["storage_url"] = entry["storage_url"]
        for role in ("recording_config", "extraction_config"):
            path = Path(entry["resources"][role]["path"])
            data = json.loads(path.read_bytes())
            data["storage_url"] = entry["storage_url"]
            if role == "extraction_config":
                data["gateway_url"] = entry["gateway_url"]
            put(path, data)
            entry["resources"][role] = pin(path, "file", digest=True)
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
                            entry["storage_url"],
                        ]
                    ).encode()
                ).hexdigest()
            },
        )
        entry["resources"]["extraction_identity"] = pin(identity, "file", digest=True)
    settings = MultiuserSettings.model_validate(env.config)
    for entry, account in zip(candidate["accounts"], settings.accounts, strict=True):
        entry["api_sha256"] = existing.account_digest(account)
        entry["modules"] = {
            name: {"state": "bound", "enabled": True if name == "storage" else None}
            for name in existing._MODULE_ROLES
        }
    # Start from a valid manifest with one pending resource, then propose its
    # addition in a *separate* file. This is a true monotonic extension.
    old = json.loads(json.dumps(candidate))
    del old["accounts"][1]["resources"]["profile_directory"]
    old["accounts"][1]["modules"]["gateway"]["state"] = "pending"
    put(store.path, old)
    store = existing.ExistingAccounts(store.path, settings.accounts)
    previous = store.load()
    additions = {
        e["subject"]: existing.ExistingBinding.model_validate(e) for e in candidate["accounts"]
    }
    assert all(additions[s].extends(previous[s]) for s in SUBJECTS)
    assert len(_catalog_frame(additions)) == size
    before = snapshot(tmp_path / "retained")
    path = private(tmp_path / "candidate") / "existing.json"
    put(path, candidate)
    original = store.path
    store.path = path
    if size == 8192:
        assert store.load() == additions
    else:
        with pytest.raises(existing.ExistingBindingError):
            store.load()
        assert store._previous == previous
        store.path = original
        assert store.load() == previous
    assert snapshot(tmp_path / "retained") == before


class SyntheticIdentityStorage:
    """One synthetic credential domain behind fixed aliases and real HTTP routes.

    MemoryStorage and the production HTTP identity handlers are real; the token
    table replaces PostgreSQL authentication. No sockets, database or deployment.
    """

    def __init__(self, credentials):
        from ear_storage.http import create_app
        from ear_storage_client import MemoryStorage

        self.credentials = dict(credentials)
        self.memory = MemoryStorage()
        self.calls = []
        self.web = TestClient(create_app(self))

    def client(self, token):
        from types import SimpleNamespace

        from ear_storage.auth import AuthenticationError
        from ear_storage_client import PermissionDenied

        if token not in self.credentials:
            raise AuthenticationError("synthetic credential rejected")
        module = self.credentials[token]
        client = self.memory.client(module)

        def publish_identity():
            if module != "adapter":
                raise PermissionDenied("synthetic scope rejected")

        return SimpleNamespace(
            module=client.module, require_recording_publish_identity=publish_identity
        )

    def request(self, request):
        assert request.method == "GET"
        assert request.url.path in {"/v1/identity", "/v1/recording-publish/identity"}
        self.calls.append((str(request.url), request.headers["Authorization"]))
        result = self.web.get(request.url.path, headers=request.headers, follow_redirects=False)
        return httpx.Response(result.status_code, content=result.content)

    def transport(self, role):
        assert role in {"api", "native", "extraction"}
        return httpx.MockTransport(self.request)


def alias_fixture(store):
    """Construct disposable alias configs, BEFORE any retained verification."""
    document = json.loads(store.path.read_bytes())
    entry = document["accounts"][0]
    entry["storage_urls"] = {
        "api": entry["storage_url"],
        "native": "http://native-old-a.invalid:18100",
        "extraction": "http://extract-old-a.invalid:8000",
    }
    account = store.accounts[entry["subject"]]
    token = next(b.storage_token.get_secret_value() for b in account.bindings if b.role == "user")
    credentials = {token: "api"}
    for role, name in existing._ROLE_CONFIGS.items():
        path = Path(entry["resources"][name]["path"])
        data = json.loads(path.read_bytes())
        data["storage_url"] = entry["storage_urls"][role]
        put(path, data)
        entry["resources"][name] = pin(path, "file", digest=True)
        credentials[data["storage_token"]] = "adapter" if role == "native" else "extraction"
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
                        entry["storage_urls"]["extraction"],
                    ]
                ).encode()
            ).hexdigest()
        },
    )
    entry["resources"]["extraction_identity"] = pin(identity, "file", digest=True)
    put(store.path, document)
    binding = existing.ExistingBinding.model_validate(entry)
    peer = SyntheticIdentityStorage(credentials)
    proof = existing.SameStorageProof(
        existing.CatalogBinding.from_binding(binding).fingerprint, peer.transport
    )
    store = existing.ExistingAccounts(
        store.path, tuple(store.accounts.values()), same_storage={binding.subject: proof}
    )
    return store, binding, peer, proof


def test_role_aliases_require_assertion_and_authorized_identity_without_writes(env, tmp_path):
    store, binding, peer, _ = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    before = snapshot(tmp_path / "retained")
    assert store.load()[binding.subject] == binding
    assert len(peer.calls) == 9
    assert {url.rsplit("/v1/", 1)[0] for url, _ in peer.calls} == set(
        binding.role_storage_urls.values()
    )
    assert snapshot(tmp_path / "retained") == before
    peer.calls.clear()
    with pytest.raises(existing.ExistingBindingError):
        existing.ExistingAccounts(store.path, tuple(store.accounts.values())).load()
    assert peer.calls == []
    assert store.load()[binding.subject] == binding
    assert snapshot(tmp_path / "retained") == before


@pytest.mark.parametrize(
    "fault",
    [
        "foreign-storage",
        "wrong-module",
        "revoked",
        "redirect",
        "timeout",
        "oversize",
        "bad-codec",
        "wrong-assertion",
    ],
)
def test_same_storage_identity_fails_closed_and_does_not_cache(env, tmp_path, fault):
    store, binding, peer, proof = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    previous = store.load()
    before = snapshot(tmp_path / "retained")
    calls = []
    foreign = SyntheticIdentityStorage({"F" * 43: "api"})

    def request(req):
        calls.append(str(req.url))
        if fault == "foreign-storage":
            # Same module vocabulary, different real credential domain.
            return foreign.request(req)
        if fault == "redirect":
            return httpx.Response(302, headers={"Location": "http://forbidden.invalid/v1/identity"})
        if fault == "timeout":
            raise httpx.ReadTimeout("PRIVATE_CREDENTIAL_DIAGNOSTIC")
        if fault == "oversize":
            return httpx.Response(200, content=b" " * 4097)
        if fault == "bad-codec":
            return httpx.Response(200, json={"codec": True, "module": "api"})
        return peer.request(req)

    if fault == "wrong-module":
        peer.credentials = dict.fromkeys(peer.credentials, "extraction")
    elif fault == "revoked":
        peer.credentials.clear()
    bad = existing.SameStorageProof(
        "0" * 64 if fault == "wrong-assertion" else proof.binding_fingerprint,
        lambda role: httpx.MockTransport(request) if role == "extraction" else peer.transport(role),
    )
    store.same_storage[binding.subject] = bad
    with pytest.raises(
        existing.ExistingBindingError, match=r"^existing account binding unavailable$"
    ):
        store.load()
    assert store._previous == previous
    assert not any("forbidden.invalid" in url for url in calls)
    assert snapshot(tmp_path / "retained") == before


@pytest.mark.parametrize("role", ["api", "native", "extraction"])
def test_each_role_config_digest_and_exact_url_is_pinned(env, tmp_path, role):
    store, binding, peer, _ = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    store.load()
    peer.calls.clear()
    if role == "api":
        account = store.accounts[binding.subject]
        store.accounts[binding.subject] = account.model_copy(
            update={"storage_url": "http://wrong.invalid"}
        )
    else:
        path = Path(binding.resources[existing._ROLE_CONFIGS[role]].path)
        path.write_bytes(path.read_bytes() + b" ")
    before = snapshot(tmp_path / "retained")
    with pytest.raises(existing.ExistingBindingError):
        store.load()
    assert peer.calls == []
    assert snapshot(tmp_path / "retained") == before


def test_legacy_aliases_never_guessed_and_unknown_roles_not_synthesized(env, tmp_path):
    store, binding, peer, _ = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    data = json.loads(store.path.read_bytes())
    del data["accounts"][0]["storage_urls"]
    put(store.path, data)
    with pytest.raises(existing.ExistingBindingError):
        store.load()
    assert peer.calls == []
    data = binding.model_dump(mode="json")
    for roles in (
        {"api": binding.storage_url},
        {**binding.storage_urls, "other": "http://other.invalid"},
        {**binding.storage_urls, "api": "http://wrong.invalid"},
    ):
        with pytest.raises(ValueError):
            existing.ExistingBinding.model_validate(data | {"storage_urls": roles})


@pytest.mark.parametrize(
    "address",
    [
        "http://user:secret@host",
        "http://host/path",
        "http://host?x",
        "http://host#x",
        "file:///etc/passwd",
        "http://host\n",
        "http://" + "x" * 2048,
    ],
)
def test_role_urls_keep_fixed_origin_validation(env, tmp_path, address):
    _store, binding, _, _ = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    data = binding.model_dump(mode="json")
    data["storage_urls"]["native"] = address
    with pytest.raises(ValueError):
        existing.ExistingBinding.model_validate(data)


def test_catalog_reserves_all_roles_deduplicates_and_pins_extensions(env, tmp_path):
    store, binding, _, _ = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    loaded = store.load()
    catalog = existing.CatalogBinding.from_binding(binding)
    assert catalog.endpoints == binding.endpoints
    assert len(catalog.endpoints) == 4
    for role in ("native", "extraction"):
        data = binding.model_dump(mode="json")
        data["storage_urls"][role] = binding.storage_url
        changed = existing.ExistingBinding.model_validate(data)
        remote = existing.CatalogBinding.from_binding(changed)
        assert len(changed.endpoints) == len(remote.endpoints) == 3
        assert not changed.extends(binding) and not remote.extends(catalog)
    # A legacy all-equal binding has two endpoints, not four counter increments.
    other = loaded[SUBJECTS[1]]
    assert len(other.endpoints) == 2
    explicit = existing.ExistingBinding.model_validate(
        other.model_dump(mode="json") | {"storage_urls": other.role_storage_urls}
    )
    assert explicit.extends(other)
    assert existing.CatalogBinding.from_binding(explicit).extends(
        existing.CatalogBinding.from_binding(other)
    )


@pytest.mark.parametrize("role", ["native", "extraction"])
def test_cross_household_role_endpoint_collision_rejected(env, tmp_path, role):
    store, binding, peer, _ = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    data = json.loads(store.path.read_bytes())
    # Collision with another household's Gateway requires no config rewrite.
    data["accounts"][1]["gateway_url"] = binding.role_storage_urls[role]
    path = Path(data["accounts"][1]["resources"]["extraction_config"]["path"])
    config = json.loads(path.read_bytes())
    config["gateway_url"] = binding.role_storage_urls[role]
    put(path, config)
    data["accounts"][1]["resources"]["extraction_config"] = pin(path, "file", digest=True)
    put(store.path, data)
    before = snapshot(tmp_path / "retained")
    with pytest.raises(existing.ExistingBindingError):
        store.load()
    assert snapshot(tmp_path / "retained") == before
    assert peer.calls == []  # Collision rejected before sending credentials.


@pytest.mark.parametrize("with_proof", [False, True])
def test_alias_runtime_missing_proof_is_unverified_never_fresh(retained_runtime, with_proof):
    cfg, mapped, slot, _, original, _ = retained_runtime
    store, binding, peer, _ = alias_fixture(original)
    if not with_proof:
        store.same_storage.clear()
    mapped = replace(
        mapped,
        existing=runtime.ExistingRuntime(
            store,
            lambda *_: runtime.MappedWork(
                (sys.executable,),
                lambda: Readiness.DISABLED,
                lambda *_: False,
            ),
        ),
    )
    result = runtime.Runtime(cfg, slot, mapped=mapped).run(
        serve=False,
        stop=Event(),
        report=lambda _: None,
    )
    assert result.prerequisites[binding.subject] == ("verified" if with_proof else "unverified")
    assert bool(peer.calls) == with_proof
    assert mapped.backend.call_count == 1
    assert all(call.args[0].plan.subject == C for call in mapped.backend.call_args_list)
    assert not (cfg.inventory.managed_runtime_resources_directory / binding.subject).exists()


@pytest.mark.parametrize("role", ["api", "native", "extraction"])
def test_fresh_collision_includes_every_existing_role(retained_runtime, role):
    cfg, mapped, slot, _, original, _ = retained_runtime
    store, binding, peer, _ = alias_fixture(original)
    data = json.loads(store.path.read_bytes())
    entry = data["accounts"][0]
    # Construct fixed loopback aliases compatible with fresh Plan endpoint keys.
    for name, port in (("native", 19400), ("extraction", 19401)):
        entry["storage_urls"][name] = f"http://127.0.0.1:{port}"
        path = Path(entry["resources"][existing._ROLE_CONFIGS[name]]["path"])
        config = json.loads(path.read_bytes())
        config["storage_url"] = entry["storage_urls"][name]
        put(path, config)
        entry["resources"][existing._ROLE_CONFIGS[name]] = pin(path, "file", digest=True)
    path = Path(entry["resources"]["extraction_identity"]["path"])
    put(
        path,
        {
            "binding": hashlib.sha256(
                json.dumps(
                    [
                        "extraction",
                        entry["consumer"],
                        entry["journal_namespace"],
                        entry["storage_urls"]["extraction"],
                    ]
                ).encode()
            ).hexdigest()
        },
    )
    entry["resources"]["extraction_identity"] = pin(path, "file", digest=True)
    put(store.path, data)
    binding = existing.ExistingBinding.model_validate(entry)
    store.same_storage[binding.subject] = existing.SameStorageProof(
        existing.CatalogBinding.from_binding(binding).fingerprint,
        peer.transport,
    )
    mapped = replace(
        mapped,
        existing=runtime.ExistingRuntime(
            store,
            lambda *_: runtime.MappedWork(
                (sys.executable,),
                lambda: Readiness.DISABLED,
                lambda *_: False,
            ),
        ),
    )
    host = runtime.Runtime(cfg, slot, mapped=mapped)
    host.run(serve=False, stop=Event(), report=lambda _: None)
    path = cfg.inventory.managed_runtime_resources_directory / C / "plan.json"
    plan = json.loads(path.read_bytes())
    plan["storage_port"] = existing.endpoint(binding.role_storage_urls[role])[1]
    put(path, plan)
    mapped.backend.verify_ready.reset_mock()
    result = host.run(serve=False, stop=Event(), report=lambda _: None)
    assert result.prerequisites[C] == result.prerequisites[binding.subject] == "conflict"
    mapped.backend.verify_ready.assert_not_called()


def test_pin_drift_during_identity_read_rejects_before_publication(env, tmp_path):
    store, binding, peer, proof = alias_fixture(retained_fixture(tmp_path / "retained", env.config))
    path = Path(binding.resources["recording_config"].path)

    def request(req):
        response = peer.request(req)
        path.write_bytes(path.read_bytes() + b" ")  # synthetic concurrent operator edit
        return response

    store.same_storage[binding.subject] = existing.SameStorageProof(
        proof.binding_fingerprint,
        lambda _: httpx.MockTransport(request),
    )
    with pytest.raises(existing.ExistingBindingError):
        store.load()
    assert store._previous == {}
    assert peer.calls


def test_unknown_pending_role_has_no_default_address(env, tmp_path):
    store = retained_fixture(tmp_path / "retained", env.config)
    entry = json.loads(store.path.read_bytes())["accounts"][0]
    entry["modules"] = {
        name: {"state": "bound" if name == "storage" else "pending", "enabled": name == "storage"}
        for name in existing._MODULE_ROLES
    }
    entry["resources"] = {"storage_config": entry["resources"]["storage_config"]}
    for key in ("gateway_url", "consumer", "journal_namespace"):
        entry.pop(key)
    binding = existing.ExistingBinding.model_validate(entry)
    assert binding.role_storage_urls == {"api": binding.storage_url}
    assert (
        existing.CatalogBinding.from_binding(binding).role_storage_urls == binding.role_storage_urls
    )
    entry["storage_urls"] = {"api": binding.storage_url, "native": binding.storage_url}
    with pytest.raises(ValueError):
        existing.ExistingBinding.model_validate(entry)
