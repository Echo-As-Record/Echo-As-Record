"""Offline migration tests: real C32 ASGI routing and synthetic Storage only."""

from __future__ import annotations

import hashlib
import json
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest
from ear_api.cli import _load_config
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_api.upstream import Upstream
from ear_contracts import new_id
from fastapi.testclient import TestClient

from modules.core.api.tests.conftest import ADMIN, STORAGE_ADMIN, STORAGE_USER
from modules.core.api.tests.test_multiuser import KEY_A, KEY_B, ORIGIN, auth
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
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux host migration")
URLS = ("http://migration-a.invalid", "http://migration-b.invalid")
SUBJECTS = ("preview-a", "preview-b")
ME = "/v1/me"
ADMIN_ACCOUNTS = "/v1/settings/accounts"
SYSTEM_MODEL = "/v1/settings/system/model"
GPS = "/v1/location-uploads"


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
    left.update(
        model_settings_file=str(model),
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


@pytest.mark.parametrize("seed_policy", [False, True], ids=["identity-only", "with-policies"])
def test_real_c32_keeps_both_logins_and_data_but_never_legacy_admin(
    inputs, monkeypatch, seed_policy
):
    source, destination, _ = inputs
    stores = (
        ProductionStorage(STORAGE_USER, GPS_A, admin=True),
        ProductionStorage(OTHER_STORAGE, GPS_B),
    )
    shared = new_id()
    only = (new_id(), new_id())
    receipts = (new_id(), new_id())
    for store, subject, own, receipt in zip(stores, SUBJECTS, only, receipts, strict=True):
        store.seed([shared, own], subject)
        store.location[receipt] = ({"id": receipt, "state": "accepted", "point_count": 1}, [])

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
        policy_path = None
        if seed_policy:
            policy_path = source.with_name("policy.json")
            put(
                policy_path,
                {
                    "version": 1,
                    "enabled_by_subject": {
                        SUBJECTS[0]: [
                            "activity_notes",
                            "sequential_records",
                            "location_upload",
                            "recording_upload",
                        ],
                        SUBJECTS[1]: ["activity_notes", "sequential_records", "location_upload"],
                    },
                },
            )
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
                for capability in ("recording_upload", "location_upload"):
                    assert new_caps.get(capability) == old_caps.get(capability)
            if seed_policy:
                path = "/v1/settings/module-controls/recording_upload"
                assert web.get(path, headers=auth(KEY_A)).json()["effective_enabled"] is True
                assert web.get(path, headers=auth(KEY_B)).json()["effective_enabled"] is False
                assert not web.get(
                    "/v1/settings/module-controls/librechat", headers=auth(KEY_B)
                ).json()["effective_enabled"]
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
