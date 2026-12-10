"""Offline migration tests: real C32 ASGI routing and synthetic Storage only."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import subprocess
import sys
import wave
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx
import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.cli import _load_config
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.upstream import Upstream
from ear_contracts import new_id
from ear_contracts.optional_sources import chat_specs
from ear_storage_client import AppendRaw, Context
from ear_storage_client.testing import make_sequential
from fastapi.testclient import TestClient

from modules.core.api.tests.conftest import ADMIN, STORAGE_ADMIN, STORAGE_USER
from modules.core.api.tests.test_multiuser import KEY_A, KEY_B, auth
from modules.core.api.tests.test_production_multiuser import (
    GPS_A,
    GPS_B,
    OTHER_STORAGE,
    ProductionStorage,
    gps,
    production_config,
)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import migrate_accounts as migration
    import migration_rollback as rollback
    from fair_slot import Binding, FairSlot, Readiness, SlotHeld, Snapshot
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux host migration")
ORIGIN = "http://127.0.0.1:18186"
IMAGE = "sha256:" + "1" * 64
URLS = ("http://migration-a.invalid", "http://migration-b.invalid")
SUBJECTS = ("preview-a", "preview-b")
ME = "/v1/me"
ADMIN_ACCOUNTS = "/v1/settings/accounts"
SYSTEM_MODEL = "/v1/settings/system/model"
GPS = "/v1/location-uploads"
RECORDING = "/v1/recording-uploads"
APPS = ("activity_notes", "sequential_records")
OWNER_MODULES = [*APPS, "recording_upload", "location_upload"]
MEMBER_MODULES = [*APPS, "location_upload"]


def private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def put(path: Path, document: dict) -> None:
    path.write_text(json.dumps(document))
    path.chmod(0o600)


@pytest.fixture
def inputs(tmp_path):
    source = private(tmp_path / "input") / "legacy.json"
    scratch = private(tmp_path / "scratch")
    model = private(tmp_path / "state") / "model.json"
    put(model, {"model": "synthetic/unchanged", "revision": 1})
    old = production_config(*URLS)
    left, right = old["accounts"]
    left["public_origin"] = right["public_origin"] = ORIGIN
    broker = private(tmp_path / "broker")
    put(
        broker / "module-center-state.json",
        {
            "version": 3,
            "recording_upload_enabled": True,
            "location_upload_enabled": True,
            "location_upload_revision": 3,
        },
    )
    left.update(
        model_settings_file=str(model),
        authenticated_module_center=True,
        module_center_directory=str(broker),
        chat_evidence_read=True,
        recording_intake_root=str(tmp_path / "spool-a"),
        recording_intake_owner=SUBJECTS[0],
    )
    gps(left, GPS_A)
    gps(right, GPS_B)
    put(source, old)
    return source, scratch / "candidate", model


def cli(capsys, source, destination, *args):
    argv = ["--legacy-config", str(source), "--stage-dir", str(destination), *args]
    try:
        status = migration.main(argv)
    except SystemExit as exc:
        assert isinstance(exc.code, int)
        status = exc.code
    out, err = capsys.readouterr()
    return subprocess.CompletedProcess(argv, status, out, err)


def snapshot(paths):
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in paths}


@pytest.mark.parametrize("admins", [(SUBJECTS[1],), SUBJECTS], ids=["second-admin", "both-admins"])
def test_stage_exact_changes_and_no_overwrite(inputs, admins, capsys):
    source, destination, model = inputs
    original = _load_config(str(source))
    old_files = snapshot([source, model])
    args = [arg for subject in admins for arg in ("--admin-subject", subject)]
    plan = cli(capsys, source, destination, *args)
    assert (plan.returncode, json.loads(plan.stdout), plan.stderr) == (
        0,
        {"status": "plan_valid"},
        "",
    )
    assert not destination.exists()

    staged = cli(capsys, source, destination, *args, "--stage")
    assert (staged.returncode, json.loads(staged.stdout), staged.stderr) == (
        0,
        {"status": "staged"},
        "",
    )
    config = destination / migration.CONFIG
    identity = destination / migration.IDENTITIES / migration.ACCOUNTS
    marker = identity.with_suffix(".json.initialized")
    assert {p.relative_to(destination) for p in destination.rglob("*")} == {
        p.relative_to(destination) for p in (config, identity.parent, identity, marker)
    }
    for path in (destination, identity.parent):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in (config, identity, marker):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.stat().st_nlink == 1

    changed = _load_config(str(config))
    assert changed.pop("account_directory_file") == str(identity)
    burned = {KEY_A, KEY_B, ADMIN, STORAGE_USER, OTHER_STORAGE, STORAGE_ADMIN, GPS_A, GPS_B}
    for lane, original_lane in zip(changed["accounts"], original["accounts"], strict=True):
        for b, old in zip(lane["bindings"], original_lane["bindings"], strict=True):
            if b["role"] == "user":
                assert b["token"] not in burned
                burned.add(b["token"])
                b["token"] = old["token"]
    assert changed == original
    assert not any(token.encode() in config.read_bytes() for token in (KEY_A, KEY_B))
    assert not any(token.encode() in identity.read_bytes() for token in burned)
    assert json.loads(identity.read_bytes()) == {
        "version": 1,
        "accounts": [
            {
                "subject": subject,
                "role": "admin" if subject in admins else "user",
                "state": "active",
                "revision": 1,
                "issued": [hashlib.sha256(login.encode("ascii")).hexdigest()],
                "initialization": "uninitialized",
            }
            for subject, login in zip(SUBJECTS, (KEY_A, KEY_B), strict=True)
        ],
    }
    sealed = snapshot([config, identity, marker])
    repeat = cli(capsys, source, destination, *args, "--stage")
    assert (repeat.returncode, repeat.stdout, repeat.stderr) == (
        1,
        "",
        "stage directory must not exist\n",
    )
    assert snapshot(sealed) == sealed
    assert snapshot(old_files) == old_files


@pytest.mark.parametrize(
    "case",
    [
        "missing_admin",
        "operator_admin",
        "repeat_admin",
        "config_alias",
        "exposed_config",
        "duplicate_keys",
        "inside_spool",
        "partial_stage",
    ],
)
def test_rejects_unsafe_input_without_writes(inputs, case, capsys):
    source, destination, model = inputs
    args = ["--admin-subject", SUBJECTS[0], "--stage"]
    if case == "missing_admin":
        args = ["--stage"]
    elif case == "operator_admin":
        args[1] = "operator"
    elif case == "repeat_admin":
        args += args[:2]
    elif case == "config_alias":
        alias = source.with_name("alias.json")
        alias.symlink_to(source)
        source = alias
    elif case == "exposed_config":
        source.chmod(0o644)
    elif case == "duplicate_keys":
        source.write_text(source.read_text().replace('"mode":', '"mode":"preview","mode":'))
    elif case == "inside_spool":
        spool = private(source.parent.parent / "spool-a")
        destination = spool / "new"
    elif case == "partial_stage":
        orphan = private(private(destination) / migration.IDENTITIES) / "accounts.json.initialized"
        orphan.write_bytes(b"incomplete")
    before = snapshot([source, model, *(p for p in destination.rglob("*") if p.is_file())])
    result = cli(capsys, source, destination, *args)
    assert result.returncode != 0
    assert not result.stdout and result.stderr
    assert not any(value in result.stderr for value in (KEY_A, KEY_B, ADMIN, str(source)))
    assert snapshot(before) == before
    assert destination.exists() == (case == "partial_stage")


@contextmanager
def synthetic_apps(monkeypatch):
    stores = (
        ProductionStorage(STORAGE_USER, GPS_A, admin=True),
        ProductionStorage(OTHER_STORAGE, GPS_B),
    )

    def no_network(*_, **__):
        pytest.fail("unexpected network access")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_network)
    with ExitStack() as stack:
        wires = {
            httpx.URL(url).host: stack.enter_context(TestClient(store.app, base_url=url))
            for url, store in zip(URLS, stores, strict=True)
        }

        def wire(request):
            reply = wires[request.url.host].request(
                request.method, str(request.url), headers=request.headers, content=request.content
            )
            return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

        monkeypatch.setattr(
            "ear_api.app.Upstream",
            lambda settings: Upstream(settings, transport=httpx.MockTransport(wire)),
        )

        def serve(path):
            settings = MultiuserSettings.model_validate(_load_config(str(path)))
            return TestClient(create_multiuser_app(settings), base_url=ORIGIN)

        yield stores, serve


def policy_snapshot(source, left=OWNER_MODULES, right=MEMBER_MODULES):
    path = source.with_name("policy.json")
    put(path, {"version": 1, "enabled_by_subject": dict(zip(SUBJECTS, (left, right), strict=True))})
    return path


@pytest.mark.parametrize("seed_policy", [False, True], ids=["identity-only", "with-policies"])
def test_real_c32_keeps_both_logins_and_data_but_never_legacy_admin(
    inputs, monkeypatch, seed_policy
):
    source, destination, _ = inputs
    with synthetic_apps(monkeypatch) as (stores, serve):
        shared = new_id()
        only = (new_id(), new_id())
        receipts = (new_id(), new_id())
        for store, subject, own, receipt in zip(stores, SUBJECTS, only, receipts, strict=True):
            store.seed([shared, own], subject)
            store.location[receipt] = ({"id": receipt, "state": "accepted", "point_count": 1}, [])

        def read_personal(web):
            result = []
            for i, (key, store, subject) in enumerate(
                zip((KEY_A, KEY_B), stores, SUBJECTS, strict=True)
            ):
                before = stores[1 - i].requests.copy()
                start = len(store.requests)
                record = web.get(f"/v1/records/activity/{shared}", headers=auth(key))
                assert (
                    record.status_code == 200
                    and record.json()["payload"]["title_md"] == subject + "-0"
                )
                assert (
                    web.get(f"/v1/records/activity/{only[1 - i]}", headers=auth(key)).status_code
                    == 404
                )
                location = web.get(GPS, headers=auth(key))
                assert location.status_code == 200 and location.json()["enabled"] is True
                assert [item["id"] for item in location.json()["items"]] == [receipts[i]]
                assert stores[1 - i].requests == before
                assert {call[2] for call in store.requests[start:]} == {
                    store.credential,
                    store.gps_token,
                }
                result.append((record.json(), location.json()))
            return result

        with serve(source) as old:
            assert old.get(ME, headers=auth(ADMIN)).json() == {
                "subject": "operator",
                "role": "admin",
            }
            original = read_personal(old)
            previous_caps = [
                old.get("/v1/session", headers=auth(key)).json() for key in (KEY_A, KEY_B)
            ]

        # No ASGI/model/Storage startup or calls during migration itself.
        calls = [store.requests.copy() for store in stores]
        policy_path = policy_snapshot(source) if seed_policy else None
        migration.migrate(
            source, destination, admin_subjects=[SUBJECTS[1]], stage=True, policy_source=policy_path
        )
        assert [store.requests for store in stores] == calls
        candidate = destination / migration.CONFIG
        with serve(candidate) as web:
            assert web.get(ME, headers=auth(KEY_A)).json() == {
                "subject": SUBJECTS[0],
                "role": "user",
            }
            assert web.get(ME, headers=auth(KEY_B)).json() == {
                "subject": SUBJECTS[1],
                "role": "admin",
            }
            assert read_personal(web) == original
            for key, old_caps in zip((KEY_A, KEY_B), previous_caps, strict=True):
                new_caps = web.get("/v1/session", headers=auth(key)).json()
                for capability in ("recording_upload", "location_upload", "chat_evidence_read"):
                    assert new_caps.get(capability) == old_caps.get(capability)
            if seed_policy:
                path = "/v1/settings/module-controls/recording_upload"
                assert web.get(path, headers=auth(KEY_A)).json()["effective_enabled"] is True
                assert web.get(path, headers=auth(KEY_B)).json()["effective_enabled"] is False
                assert (
                    web.get(
                        "/v1/settings/module-controls/librechat", headers=auth(KEY_B)
                    ).status_code
                    == 404
                )
                assert (
                    web.get("/v1/settings/system/module-controls", headers=auth(KEY_B)).status_code
                    == 200
                )
                assert (
                    web.get("/v1/settings/system/module-controls", headers=auth(KEY_A)).status_code
                    == 403
                )
            assert web.get(ADMIN_ACCOUNTS, headers=auth(KEY_A)).status_code == 403
            directory = web.get(ADMIN_ACCOUNTS, headers=auth(KEY_B)).json()["accounts"]
            assert {a["subject"] for a in directory} == set(SUBJECTS)
            assert web.get(SYSTEM_MODEL, headers=auth(KEY_A)).status_code == 403
            model = web.get(SYSTEM_MODEL, headers=auth(KEY_B))
            assert model.status_code == 200 and model.json() == {
                "model": "synthetic/unchanged",
                "revision": 1,
            }
            assert stores[0].requests[-1] == ("GET", "v1/management/plugins", STORAGE_ADMIN)
            assert web.get("/v1/settings/model", headers=auth(KEY_B)).status_code == 404
            placeholders = [
                lane["bindings"][0]["token"] for lane in _load_config(str(candidate))["accounts"]
            ]
            calls = [store.requests.copy() for store in stores]
            for token in (
                None,
                ADMIN,
                *placeholders,
                STORAGE_ADMIN,
                STORAGE_USER,
                OTHER_STORAGE,
                GPS_A,
                GPS_B,
            ):
                for route in (ME, ADMIN_ACCOUNTS, SYSTEM_MODEL, "/v1/records/activity"):
                    reply = web.get(route, headers=auth(token) if token else {})
                    assert reply.status_code == 401 and reply.json() == {"code": "unauthenticated"}
            assert [store.requests for store in stores] == calls
            # A missing directory marker fails closed, not back to the static credentials.
            (destination / migration.IDENTITIES / "accounts.json.initialized").unlink()
            assert web.get(ME, headers=auth(KEY_A)).status_code == 503
            assert web.get(ADMIN_ACCOUNTS, headers=auth(KEY_B)).status_code == 503
            assert web.get(SYSTEM_MODEL, headers=auth(ADMIN)).status_code == 401
            assert [store.requests for store in stores] == calls


@pytest.mark.parametrize(
    "case",
    [
        "missing-subject",
        "extra-subject",
        "unknown-module",
        "duplicate-module",
        "existing-root",
        "not-private",
    ],
)
def test_stage_policy_refuses_ambiguous_or_replacement_input(inputs, capsys, case):
    source, destination, _ = inputs
    path = source.with_name("policy.json")
    modules = {SUBJECTS[0]: ["recording_upload"], SUBJECTS[1]: []}
    if case == "missing-subject":
        del modules[SUBJECTS[1]]
    elif case == "extra-subject":
        modules["extra"] = []
    elif case == "unknown-module":
        modules[SUBJECTS[1]] = ["external"]
    elif case == "duplicate-module":
        modules[SUBJECTS[1]] = ["activity_notes", "activity_notes"]
    elif case == "existing-root":
        old = _load_config(str(source))
        old["account_module_settings_directory"] = str(private(source.parent / "old-policy"))
        put(source, old)
    put(path, {"version": 1, "enabled_by_subject": modules})
    if case == "not-private":
        path.chmod(0o644)
    before = snapshot([source, path])
    result = cli(
        capsys,
        source,
        destination,
        "--admin-subject",
        SUBJECTS[0],
        "--module-policy",
        str(path),
        "--stage",
    )
    assert result.returncode != 0
    assert not destination.exists()
    assert snapshot(before) == before


@pytest.mark.parametrize("missing", OWNER_MODULES)
def test_policy_cannot_hide_live_owner_paths(inputs, capsys, missing):
    source, destination, _ = inputs
    path = policy_snapshot(source, [module for module in OWNER_MODULES if module != missing])
    result = cli(
        capsys, source, destination, "--admin-subject", SUBJECTS[0], "--module-policy", str(path)
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        "",
        "module policy would disable an existing application or intake\n",
    )
    assert not destination.exists()


def test_policy_respects_existing_broker_pause(inputs):
    source, stage_dir, _ = inputs
    broker = Path(_load_config(str(source))["accounts"][0]["module_center_directory"])
    state = broker / "module-center-state.json"
    put(state, json.loads(state.read_bytes()) | {"recording_upload_enabled": False})
    path = policy_snapshot(source, [m for m in OWNER_MODULES if m != "recording_upload"])
    before = snapshot([source, state, path])
    migration.migrate(
        source, stage_dir, admin_subjects=[SUBJECTS[0]], stage=True, policy_source=path
    )
    assert snapshot(before) == before


@pytest.fixture
def apps(monkeypatch):
    with synthetic_apps(monkeypatch) as running:
        yield running


def test_directory_aware_rollback_preserves_live_roles_revocations_and_slots(inputs, apps):
    source, destination, model = inputs
    (owner, _), serve = apps
    legacy_doc = _load_config(str(source))
    lane = legacy_doc["accounts"][0]
    spool = Path(lane["recording_intake_root"])
    broker = Path(lane["module_center_directory"]) / "module-center-state.json"
    intake = RecordingIntake(spool)
    wav = io.BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0" * 128_000)
    wav.seek(0)
    receipt = intake.accept(
        wav,
        collection_channel_id="fixture:recording",
        source="fixture",
        source_id="fixture-1",
        started_at="2026-01-01T00:00:00Z",
        media_type="audio/wav",
    )
    intake.arm_new_uploads()
    watermark = intake._cutover()
    assert watermark > 0

    chat = make_sequential(
        "chat_message",
        {
            "source_system": "librechat",
            "text": "synthetic chat",
            "role": "user",
            "conversation_id": "c1",
            "message_id": "m1",
        },
        start="2026-01-01T00:00:00Z",
        collection_channel_id="librechat:demo",
        preprocessor_id="librechat-chat",
        display_text="synthetic chat",
    )
    owner.storage.registry = owner.storage.registry.extend_core(*chat_specs())
    owner.storage.client("adapter").write(
        [AppendRaw(chat)],
        Context.system(),
    ).check()
    gps_id = new_id()
    owner.location[gps_id] = ({"id": gps_id, "state": "accepted", "point_count": 1}, [])
    slot_dir = private(destination.parent / "existing-slot")
    slot = FairSlot(
        slot_dir, [Binding(SUBJECTS[0], lambda: Snapshot(Readiness.READY), lambda _: None)]
    )
    slot.initialize()
    with slot.acquire() as lease:
        assert lease is not None
        lease.hold()
    held = slot.pending()
    assert held is not None

    def owner_view(web):
        headers = auth(KEY_A)
        results = []
        for route in (
            "/v1/web-views",
            GPS,
            f"{RECORDING}/{receipt.id}",
            f"/v1/source-evidence/{chat.id}",
        ):
            response = web.get(route, headers=headers)
            assert response.status_code == 200
            results.append(response.json())
        assert {m["id"] for m in results[0]["modules"]} == {
            *APPS,
            "recording_upload",
            "location_upload",
        }
        assert [item["id"] for item in results[1]["items"]] == [gps_id]
        assert results[2]["state"] == "queued"
        assert results[3]["text"] == "synthetic chat"
        return results

    with serve(source) as old:
        original = owner_view(old)

    candidate = destination / migration.CONFIG
    policy_source = policy_snapshot(source)
    unchanged = snapshot(
        [
            source,
            model,
            broker,
            policy_source,
            *slot_dir.iterdir(),
            *(path for path in spool.rglob("*") if path.is_file()),
        ]
    )
    migration.migrate(
        source, destination, admin_subjects=[SUBJECTS[0]], stage=True, policy_source=policy_source
    )
    rollback.rollback_gate(candidate, IMAGE, seal=True)
    state = destination / migration.IDENTITIES / migration.ACCOUNTS
    seed = state.read_bytes()
    with serve(candidate) as live:
        assert owner_view(live) == original
        assert live.get(ME, headers=auth(KEY_A)).json()["role"] == "admin"
        assert live.get(ME, headers=auth(KEY_B)).json()["role"] == "user"
        for actor, subject, role in ((KEY_A, SUBJECTS[1], "admin"), (KEY_B, SUBJECTS[0], "user")):
            reply = live.put(
                f"{ADMIN_ACCOUNTS}/{subject}/role",
                headers=auth(actor) | {"Origin": ORIGIN},
                json={"expected_revision": 1, "role": role},
            )
            assert reply.status_code == 200 and reply.json()["revision"] == 2
        admin = auth(KEY_B) | {"Origin": ORIGIN}
        created = live.post(ADMIN_ACCOUNTS, headers=admin, json={"subject": "synthetic-extra"})
        assert created.status_code == 201
        retired = created.json()["credential"]
        extra = ADMIN_ACCOUNTS + "/synthetic-extra"
        assert (
            live.post(extra + "/disable", headers=admin, json={"expected_revision": 1}).status_code
            == 200
        )
        assert live.get(ME, headers=auth(retired)).status_code == 401
        rotated = live.post(extra + "/reenable", headers=admin, json={"expected_revision": 2})
        assert rotated.status_code == 200
        replacement = rotated.json()["credential"]
        withdrawn = live.post(ADMIN_ACCOUNTS, headers=admin, json={"subject": "synthetic-removed"})
        assert withdrawn.status_code == 201
        tombstoned = withdrawn.json()["credential"]
        removed = live.post(
            ADMIN_ACCOUNTS + "/synthetic-removed/remove",
            headers=admin,
            json={"expected_revision": 1},
        )
        assert removed.status_code == 200 and removed.json()["state"] == "removed"
        control_path = "/v1/settings/module-controls/sequential_records"
        pref = live.put(
            control_path, headers=admin, json={"enabled": False, "expected_revision": 1}
        )
        assert pref.status_code == 200
        live_preference = pref.json()
    assert state.read_bytes() != seed
    live_files = snapshot(
        [
            state,
            state.with_suffix(".json.initialized"),
            candidate,
            destination / rollback.RECEIPT,
            *(destination / migration.POLICY).iterdir(),
        ]
    )

    # No state is restored; restart a separate ASGI instance implementing the fallback contract.
    rollback.rollback_gate(candidate, IMAGE)
    with serve(candidate) as fallback:
        assert fallback.get(ME, headers=auth(KEY_A)).json() == {
            "subject": SUBJECTS[0],
            "role": "user",
        }
        assert fallback.get(ME, headers=auth(KEY_B)).json() == {
            "subject": SUBJECTS[1],
            "role": "admin",
        }
        assert fallback.get(SYSTEM_MODEL, headers=auth(KEY_A)).status_code == 403
        assert fallback.get(SYSTEM_MODEL, headers=auth(KEY_B)).status_code == 200
        assert owner_view(fallback) == original
        assert fallback.get(control_path, headers=auth(KEY_B)).json() == live_preference
        for rejected in (ADMIN, retired, tombstoned):
            assert fallback.get(ME, headers=auth(rejected)).status_code == 401
        assert fallback.get(ME, headers=auth(replacement)).json()["subject"] == "synthetic-extra"
        accounts = fallback.get(ADMIN_ACCOUNTS, headers=auth(KEY_B)).json()["accounts"]
        assert {a["subject"] for a in accounts if a["state"] == "removed"} == {"synthetic-removed"}
        assert {a["subject"]: a["revision"] for a in accounts} == {
            SUBJECTS[0]: 2,
            SUBJECTS[1]: 2,
            "synthetic-extra": 3,
            "synthetic-removed": 2,
        }
    with pytest.raises(SlotHeld), slot.acquire():
        pytest.fail("rollback released an unresolved existing slot")
    assert slot.pending() == held and intake._cutover() == watermark
    assert snapshot(live_files) == live_files
    assert snapshot(unchanged) == unchanged


@pytest.mark.parametrize(
    "case",
    [
        "unsealed",
        "other-image",
        "legacy-config",
        "changed-config",
        "lost-marker",
        "replaced-marker",
    ],
)
def test_rollback_gate_rejects_without_writes(inputs, case, capsys):
    source, destination, _ = inputs
    migration.migrate(source, destination, admin_subjects=[SUBJECTS[0]], stage=True)
    config = destination / migration.CONFIG
    if case != "unsealed":
        rollback.rollback_gate(config, IMAGE, seal=True)
    if case == "changed-config":
        config.write_bytes(config.read_bytes() + b" ")
    if case in {"lost-marker", "replaced-marker"}:
        marker = destination / migration.IDENTITIES / "accounts.json.initialized"
        raw = marker.read_bytes()
        marker.rename(marker.with_name("old-marker"))
        if case == "replaced-marker":
            marker.write_bytes(raw)
            marker.chmod(0o600)
    if case == "legacy-config":
        put(config, _load_config(str(source)))
    image = "sha256:" + "2" * 64 if case == "other-image" else IMAGE
    before = snapshot([source, *(p for p in destination.rglob("*") if p.is_file())])
    assert rollback.main(["check", "--config", str(config), "--fallback-image-id", image]) == 1
    out, err = capsys.readouterr()
    assert not out and err
    assert not any(value in err for value in (KEY_A, KEY_B, ADMIN, str(config), image))
    assert snapshot(before) == before
