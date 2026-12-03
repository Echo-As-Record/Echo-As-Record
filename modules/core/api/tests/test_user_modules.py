"""Interaction HTTP over independent Storage identities and real SDK stores."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from ear_api import interaction_paths, module_manifests, multiuser
from ear_api.cli import main
from ear_api.module_manifests import ModuleManifest
from ear_module_sdk.interactions import ModuleInteractions
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import STORAGE_ADMIN, STORAGE_USER, tcp_server
from .test_multiuser import KEY_A, KEY_B, ORIGIN, AccountStorage, auth, configuration

LIST = "/v1/user-modules"
DIGEST = LIST + "/daily_digest"
OTHER = LIST + "/unrelated_math"
ID = "93990ef8-34b5-41f9-9c85-4bd83590f8d2"
ID_V7 = "018fa000-0000-7000-8000-000000000001"
PREFIX = {
    "type": "string",
    "label": "Prefix",
    "description": "Text before the digest",
    "default": "Digest",
    "max_length": 50,
}
DAYS = {
    "type": "integer",
    "label": "Days",
    "description": "Days to include",
    "default": 1,
    "min": 1,
    "max": 7,
}


def manifest(module, **parts):
    return {
        "api_version": 1,
        "metadata": {
            "id": module,
            "name": "Testing " + module,
            "description": "Synthetic module",
            "category": "application",
        },
        **parts,
    }


def install(catalog, module, **parts):
    path = catalog / module
    path.mkdir()
    (path / "manifest.json").write_text(json.dumps(manifest(module, **parts)))


def provision(root, module, defaults):
    path = root / module
    path.mkdir(mode=0o700)
    store = ModuleInteractions(path)
    store.initialize(defaults)
    return store


@pytest.fixture
def layout(tmp_path):
    base = tmp_path.resolve()
    catalog, a, b = (base / name for name in ("catalog", "account-a", "account-b"))
    for directory in (catalog, a, b):
        directory.mkdir(mode=0o700)
    return catalog, a, b


def config_for(layout, *endpoints):
    catalog, a, b = layout
    return {
        **configuration(*endpoints),
        "interaction_catalog_directory": str(catalog),
        "interaction_roots": {"preview-a": str(a), "preview-b": str(b)},
    }


@pytest.fixture
def enabled(layout, monkeypatch):
    catalog, a, b = layout
    package_dir = catalog.parent / "packaged"
    packaged_manifests = package_dir / "installed_modules"
    packaged_manifests.mkdir(parents=True)
    monkeypatch.setattr(module_manifests, "_PACKAGE_DIR", package_dir)
    install(packaged_manifests, "packaged_only", interaction={"job_fields": {}})
    provision(a, "packaged_only", {})
    install(
        catalog,
        "daily_digest",
        config={
            "operational_token": {
                "type": "credential_ref",
                "label": "Operational token",
                "description": "Only for the worker",
                "default": "env:INTERNAL_SERVICE_TOKEN",
            },
            "service_tuning": {**DAYS, "default": 6},
            "prefix": {**PREFIX, "default": "NOT_PERSONAL"},
        },
        interaction={
            "settings": {"prefix": PREFIX},
            "job_fields": {"days": DAYS},
            "job_label": "Build digest",
        },
    )
    install(
        catalog,
        "unrelated_math",
        interaction={"job_fields": {}},
        frontend={"label": "Not published", "view_id": "unrelated-math", "assets": ["external.js"]},
    )
    (catalog / "unrelated_math" / "external.js").write_text("/* not for preview */")
    install(catalog, "b_only", interaction={"settings": {"prefix": PREFIX}})
    install(catalog, "presentation_only", config={"prefix": PREFIX})
    stores = {
        "a": provision(a, "daily_digest", {"prefix": "Digest"}),
        "b": provision(b, "daily_digest", {"prefix": "Digest"}),
        "other": provision(a, "unrelated_math", {}),
        "b_only": provision(b, "b_only", {"prefix": "Digest"}),
    }
    provision(a, "presentation_only", {})
    provision(a, "not_in_catalog", {})
    sa, sb = AccountStorage(STORAGE_USER), AccountStorage(STORAGE_ADMIN)
    original = multiuser.discover_installed_modules
    discovery = []

    def discover(*args, **kwargs):
        discovery.append(kwargs["external_dir"])
        return original(*args, **kwargs)

    monkeypatch.setattr(multiuser, "discover_installed_modules", discover)
    with tcp_server(sa.app) as url_a, tcp_server(sb.app) as url_b:
        settings = multiuser.MultiuserSettings.model_validate(config_for(layout, url_a, url_b))
        with TestClient(multiuser.create_multiuser_app(settings), base_url=ORIGIN) as client:
            yield client, stores, sa, sb
    assert discovery == [catalog]


def update(client, key, prefix, rev=1, *, extra_headers=None):
    return client.put(
        DIGEST + "/settings",
        json={"expected_revision": rev, "values": {"prefix": prefix}},
        headers={**auth(key), **(extra_headers or {})},
    )


def submit(client, key, days, request_id=ID):
    return client.post(
        DIGEST + "/jobs",
        headers=auth(key),
        json={
            "request_id": request_id,
            "payload": {"days": days},
        },
    )


def test_module_and_settings_are_visible_only_by_provisioning(enabled):
    client, stores, _, b = enabled
    assert client.get("/v1/session", headers=auth(KEY_A)).json()["user_modules"] is True
    assert "user_modules" not in client.get("/v1/session").json()
    assert [row["module_id"] for row in client.get(LIST, headers=auth(KEY_A)).json()["items"]] == [
        "daily_digest",
        "unrelated_math",
    ]
    assert b.requests == []
    assert [row["module_id"] for row in client.get(LIST, headers=auth(KEY_B)).json()["items"]] == [
        "b_only",
        "daily_digest",
    ]
    reply = client.get(DIGEST, headers=auth(KEY_A))
    detail = reply.json()
    assert set(detail) == {
        "module_id",
        "name",
        "description",
        "category",
        "version",
        "has_settings",
        "has_jobs",
        "settings_fields",
        "job_fields",
        "job_label",
        "settings",
        "jobs",
    }
    assert detail["settings_fields"] == {
        "prefix": {k: v for k, v in PREFIX.items() if k != "default"}
    }
    assert detail["job_fields"] == {"days": {k: v for k, v in DAYS.items() if k != "default"}}
    assert not any(
        secret in reply.text
        for secret in (
            "INTERNAL_SERVICE_TOKEN",
            "operational_token",
            "service_tuning",
            "NOT_PERSONAL",
            "preview-a",
            KEY_A,
        )
    )
    assert reply.headers["cache-control"] == "no-store"
    assert "set-cookie" not in reply.headers
    assert update(
        client, KEY_A, "A only", extra_headers={"X-Forwarded-User": "preview-b"}
    ).json() == {
        "revision": 2,
        "values": {"prefix": "A only"},
    }
    assert update(client, KEY_A, "A only", rev=2).json()["revision"] == 2
    assert update(client, KEY_A, "A only").json() == {"code": "revision_mismatch"}
    assert update(client, KEY_A, "A only", rev=2**53 - 1).status_code == 409
    assert update(client, KEY_A, "A only", rev=2**53).status_code == 422
    assert client.get(DIGEST, headers=auth(KEY_B)).json()["settings"] == {
        "revision": 1,
        "values": {"prefix": "Digest"},
    }
    assert update(client, KEY_B, "B only").json()["values"] == {"prefix": "B only"}
    assert stores["a"].settings()["values"] == {"prefix": "A only"}
    assert stores["b"].settings()["values"] == {"prefix": "B only"}

    for path, unauthorized in (
        (OTHER, KEY_B),
        (LIST + "/b_only", KEY_A),
        (LIST + "/presentation_only", KEY_A),
        (LIST + "/packaged_only", KEY_A),
        (LIST + "/not_in_catalog", KEY_A),
    ):
        for method, ending, data in (
            ("GET", "", None),
            ("GET", "/jobs", None),
            ("GET", "/jobs/" + ID, None),
            ("PUT", "/settings", {"expected_revision": 1, "values": {}}),
            ("POST", "/jobs", {"request_id": ID, "payload": {}}),
        ):
            missing = client.request(method, path + ending, headers=auth(unauthorized), json=data)
            assert missing.status_code == 404
            assert missing.json() == {"code": "not_found"}


def test_simultaneous_settings_cas_has_one_winner_per_account(enabled):
    client, stores, _, _ = enabled
    start = Barrier(2, timeout=5)

    def attempt(prefix):
        start.wait()
        return update(client, KEY_A, prefix)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(attempt, ["First", "Second"]))
    winner, loser = sorted(responses, key=lambda result: result.status_code)
    assert winner.status_code == 200
    assert loser.status_code == 409 and loser.json() == {"code": "revision_mismatch"}
    assert winner.json() == stores["a"].settings()
    assert winner.json()["revision"] == 2
    assert winner.json()["values"]["prefix"] in {"First", "Second"}
    assert stores["b"].settings() == {"revision": 1, "values": {"prefix": "Digest"}}


def test_colliding_ids_and_worker_computed_results_do_not_cross_accounts(enabled):
    client, stores, _, _ = enabled
    assert update(client, KEY_A, "Alpha").status_code == 200
    assert update(client, KEY_B, "Beta").status_code == 200
    queued = {"request_id": ID, "state": "queued"}
    assert submit(client, KEY_A, 2).json() == queued
    assert submit(client, KEY_A, 2).json() == queued
    other_payload = submit(client, KEY_A, 3)
    assert other_payload.status_code == 409 and other_payload.json() == {
        "code": "request_id_conflict"
    }
    path = DIGEST + "/jobs/" + ID
    assert client.get(path, headers=auth(KEY_B)).json() == {"code": "job_not_found"}
    assert client.get(DIGEST + "/jobs", headers=auth(KEY_B)).json() == {"items": []}
    assert submit(client, KEY_B, 3).json() == queued

    def compute(_rid, payload, settings):
        return {"value": settings["values"]["prefix"] + " " + "x" * payload["days"]}

    assert stores["a"].run_once(compute) is not None
    assert client.get(path, headers=auth(KEY_B)).json() == queued
    assert stores["b"].run_once(compute) is not None
    for key, days, value in ((KEY_A, 2, "Alpha xx"), (KEY_B, 3, "Beta xxx")):
        expected = {"request_id": ID, "state": "succeeded", "result": {"value": value}}
        assert client.get(path, headers=auth(key)).json() == expected
        assert submit(client, key, days).json() == expected
        summary = {"request_id": ID, "state": "succeeded"}
        assert client.get(DIGEST + "/jobs", headers=auth(key)).json() == {"items": [summary]}
        assert client.get(DIGEST, headers=auth(key)).json()["jobs"] == [summary]

    reply = client.get(OTHER, headers=auth(KEY_A)).json()
    assert (
        reply["job_fields"] == {} and reply["settings_fields"] == {} and reply["settings"] is None
    )
    assert (
        client.post(
            OTHER + "/jobs", headers=auth(KEY_A), json={"request_id": ID_V7, "payload": {}}
        ).status_code
        == 200
    )
    assert (
        client.put(
            OTHER + "/settings", headers=auth(KEY_A), json={"expected_revision": 1, "values": {}}
        ).status_code
        == 404
    )
    assert client.get(LIST + "/b_only/jobs", headers=auth(KEY_B)).status_code == 404


def test_every_operation_requires_current_storage_identity(enabled):
    client, stores, a, b = enabled
    requests = [
        ("GET", LIST, None),
        ("GET", DIGEST, None),
        ("GET", DIGEST + "/jobs", None),
        ("GET", DIGEST + "/jobs/" + ID, None),
        ("PUT", DIGEST + "/settings", {"expected_revision": 1, "values": {"prefix": "Alpha"}}),
        ("POST", DIGEST + "/jobs", {"request_id": ID, "payload": {"days": 1}}),
    ]
    client.cookies.set("token", KEY_B)
    for method, path, data in requests:
        for headers in (
            {},
            auth(STORAGE_USER),
            {"X-User-ID": "preview-a"},
            list(auth(KEY_A).items()) * 2,
        ):
            assert client.request(method, path, json=data, headers=headers).status_code == 401
    assert a.requests == b.requests == []
    assert client.get(LIST, headers=auth(KEY_A)).status_code == 200
    a.revoked.add(STORAGE_USER)
    for method, path, data in requests:
        result = client.request(method, path, json=data, headers=auth(KEY_A))
        assert result.status_code == 401 and result.json() == {"code": "unauthenticated"}
    assert len(a.requests) == len(requests) + 1
    assert {request[:2] for request in a.requests} == {("GET", "v1/identity")}
    assert b.requests == [] and stores["a"].jobs() == []
    assert stores["a"].settings()["revision"] == 1
    assert client.get(LIST, headers=auth(KEY_B)).status_code == 200


def test_boundary_and_manifest_are_closed(enabled):
    client, stores, _, _ = enabled
    for method, path, kwargs, status in (
        ("GET", LIST + "?subject=preview-b", {}, 422),
        ("GET", LIST + "?token=foo&token=bar", {}, 422),
        ("GET", LIST, {"content": "{}"}, 422),
        ("GET", LIST, {"headers": {"Origin": "https://bad.invalid"}}, 403),
        ("POST", LIST, {"json": {}}, 405),
        ("PATCH", DIGEST + "/settings", {"json": {}}, 405),
        ("GET", DIGEST + "/jobs/" + ID.upper(), {}, 422),
        ("GET", DIGEST + "/jobs/short", {}, 422),
        ("GET", DIGEST + "/../", {}, 404),
        ("POST", DIGEST + "/jobs", {"content": "{}"}, 415),
        ("POST", DIGEST + "/jobs", {"content": b"x" * 65537}, 413),
        ("POST", DIGEST + "/jobs", {"headers": {"Content-Encoding": "gzip"}, "json": {}}, 415),
        ("POST", DIGEST + "/jobs", {"headers": {"Host": "wrong.invalid"}, "json": {}}, 403),
        (
            "POST",
            DIGEST + "/jobs",
            {
                "headers": {"Content-Type": "application/json"},
                "content": '{"payload":{},"payload":{}}',
            },
            422,
        ),
    ):
        extra_headers = kwargs.pop("headers", {})
        assert isinstance(extra_headers, dict)
        headers = {**auth(KEY_A), **extra_headers}
        result = client.request(method, path, headers=headers, **kwargs)
        assert result.status_code == status, (method, path, result.text)
    for data in (
        {"days": 0},
        {"days": 8},
        {"days": True},
        {"days": 1.0},
        {"days": "1"},
        {"days": {"integer": 1}},
        {},
        {"days": 1, "subject": "preview-b"},
        {"days": 1, "operational_token": "env:NOT_AUTHORITY"},
    ):
        assert (
            client.post(
                DIGEST + "/jobs", headers=auth(KEY_A), json={"request_id": ID, "payload": data}
            ).status_code
            == 422
        )
    for request in (
        {"expected_revision": True, "values": {"prefix": "x"}},
        {"expected_revision": 1, "values": {}},
        {"expected_revision": 1, "values": {"prefix": "x"}, "subject": "preview-b"},
        {"expected_revision": 1, "values": {"prefix": "x", "service_tuning": 2}},
        {"expected_revision": 1, "values": {"operational_token": "env:NOT_AUTHORITY"}},
    ):
        assert (
            client.put(DIGEST + "/settings", headers=auth(KEY_A), json=request).status_code == 422
        )
    assert stores["a"].settings()["revision"] == 1 and stores["a"].jobs() == []


@pytest.mark.parametrize("field_group", ["settings", "job_fields"])
@pytest.mark.parametrize(
    "name,spec",
    [
        (
            "connection",
            {
                **PREFIX,
                "type": "credential_ref",
                "default": "env:INTERNAL_TOKEN",
                "max_length": None,
            },
        ),
        ("password_hint", PREFIX),
        ("subject", PREFIX),
        ("scope", PREFIX),
        ("prefix", {**PREFIX, "apply": "restart"}),
    ],
)
def test_invalid_interaction_fields_are_rejected(field_group, name, spec):
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(manifest("testing", interaction={field_group: {name: spec}}))


def test_interaction_manifest_rejects_undeclared_group_names():
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(
            manifest("testing", interaction={"user_settings": {"prefix": PREFIX}})
        )


def test_catalog_rejects_bad_interaction_before_app_start(layout):
    install(layout[0], "invalid", interaction={"job_fields": {"user_id": PREFIX}})
    settings = multiuser.MultiuserSettings.model_validate(config_for(layout))
    with pytest.raises(ValueError, match="invalid module manifest"):
        multiuser.create_multiuser_app(settings)


def test_disabled_preview_does_not_register_routes():
    settings = multiuser.MultiuserSettings.model_validate(configuration())
    with TestClient(multiuser.create_multiuser_app(settings), base_url=ORIGIN) as client:
        for headers in ({}, auth(KEY_A)):
            assert client.get(LIST, headers=headers).status_code == 404
        assert "user_modules" not in client.get("/v1/session", headers=auth(KEY_A)).json()


@pytest.mark.parametrize(
    "change",
    [
        "missing_catalog",
        "missing_catalog_empty_roots",
        "missing_roots",
        "missing_subject",
        "extra_subject",
        "same_root",
        "nested_root",
        "catalog",
        "symlink_root",
        "symlink_catalog",
        "noncanonical",
        "relative",
        "not_private",
        "not_directory",
        "missing",
        "inside_spool",
        "spool_inside_root",
        "spool_inside_catalog",
    ],
)
def test_rejects_unsafe_interaction_paths(layout, change):
    catalog, a, b = layout
    config = config_for(layout)
    roots = config["interaction_roots"]
    if change == "missing_catalog":
        del config["interaction_catalog_directory"]
    elif change == "missing_catalog_empty_roots":
        del config["interaction_catalog_directory"]
        config["interaction_roots"] = {}
    elif change == "missing_roots":
        del config["interaction_roots"]
    elif change == "missing_subject":
        del roots["preview-b"]
    elif change == "extra_subject":
        roots["preview-c"] = str(b)
    elif change == "same_root":
        roots["preview-b"] = str(a)
    elif change == "nested_root":
        (a / "child").mkdir(mode=0o700)
        roots["preview-b"] = str(a / "child")
    elif change == "catalog":
        roots["preview-b"] = str(catalog)
    elif change == "symlink_root":
        alias = a.parent / "alias"
        alias.symlink_to(a, target_is_directory=True)
        roots["preview-a"] = str(alias)
    elif change == "symlink_catalog":
        alias = a.parent / "alias"
        alias.symlink_to(catalog, target_is_directory=True)
        config["interaction_catalog_directory"] = str(alias)
    elif change == "noncanonical":
        roots["preview-a"] = str(b / ".." / a.name)
    elif change == "relative":
        roots["preview-a"] = a.name
    elif change == "not_private":
        a.chmod(0o750)
    elif change == "not_directory":
        item = a.parent / "file"
        item.touch(mode=0o600)
        roots["preview-a"] = str(item)
    elif change == "missing":
        roots["preview-a"] = str(a.parent / "missing")
    else:
        spool = {
            "inside_spool": a.parent,
            "spool_inside_root": a / "spool",
            "spool_inside_catalog": catalog / "spool",
        }[change]
        config["accounts"][1]["recording_intake_root"] = str(spool)
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(config)


def test_rejects_bind_alias_of_another_roots_subtree(layout, monkeypatch):
    # Model Linux's same-device bind metadata without needing CAP_SYS_ADMIN in pytest.
    _, a, b = layout
    mounts = interaction_paths._mounts()
    real_id = interaction_paths._mount_id
    with interaction_paths._directory(a) as fd:
        mount = mounts[real_id(fd)]
    fake_id = max(mounts) + 1
    mounts[fake_id] = interaction_paths._Mount(
        mount.device,
        mount.root / a.relative_to(mount.point) / "subdir",
        b,
    )
    monkeypatch.setattr(interaction_paths, "_mounts", lambda: mounts)
    monkeypatch.setattr(
        interaction_paths,
        "_mount_id",
        lambda fd: fake_id if Path(os.readlink(f"/proc/self/fd/{fd}")) == b else real_id(fd),
    )
    with pytest.raises(ValidationError):
        multiuser.MultiuserSettings.model_validate(config_for(layout))


def test_unprovisioned_or_unsafe_module_never_falls_back(enabled, layout, monkeypatch):
    client, _, _, _ = enabled
    _, a, b = layout
    aliased = a / "b_only"
    aliased.symlink_to(b / "b_only", target_is_directory=True)
    assert client.get(LIST + "/b_only", headers=auth(KEY_A)).status_code == 404
    aliased.unlink()
    aliased.mkdir()
    aliased.chmod(0o755)  # Explicit fixture mode, even under a restrictive process umask.
    assert client.get(LIST + "/b_only", headers=auth(KEY_A)).status_code == 404
    aliased.chmod(0o700)
    assert client.get(LIST + "/b_only", headers=auth(KEY_A)).json() == {"code": "store_unavailable"}
    assert list(aliased.iterdir()) == []  # The API did not initialize or change the store.

    mounts = interaction_paths._mounts()
    mounts[max(mounts) + 1] = interaction_paths._Mount("0:0", Path("/"), a / "daily_digest" / "db")
    monkeypatch.setattr(interaction_paths, "_mounts", lambda: mounts)
    assert client.get(DIGEST, headers=auth(KEY_A)).status_code == 404
    assert client.get(DIGEST, headers=auth(KEY_B)).status_code == 200
    a.rename(a.with_name("original-a"))
    a.mkdir(mode=0o700)
    assert client.get(LIST, headers=auth(KEY_A)).json() == {"code": "store_unavailable"}
    assert client.get(LIST, headers=auth(KEY_B)).status_code == 200


def test_sdk_capacity_deadline_and_drift_are_sanitized(enabled, layout):
    client, stores, _, _ = enabled
    store = stores["a"]
    assert submit(client, KEY_A, 1).status_code == 200
    for _ in range(127):
        store.submit(str(uuid4()), {"days": 1})
    full = submit(client, KEY_A, 1, str(uuid4()))
    assert full.status_code == 409 and full.json() == {"code": "queue_full"}
    assert submit(client, KEY_A, 1).status_code == 200  # Exact replay even when full.
    assert submit(client, KEY_B, 1).status_code == 200

    fd = os.open(layout[1] / "daily_digest", os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        reply = client.get(DIGEST, headers=auth(KEY_A))
        assert reply.status_code == 503 and reply.json() == {"code": "store_unavailable"}
    finally:
        os.close(fd)

    store.update_settings(1, {"prefix": "good", "undeclared": "not for browser"})
    reply = client.get(DIGEST, headers=auth(KEY_A))
    assert reply.status_code == 503 and reply.json() == {"code": "store_unavailable"}
    assert submit(client, KEY_A, 1, str(uuid4())).status_code == 503
    assert client.get(DIGEST, headers=auth(KEY_B)).status_code == 200


def test_sdk_payload_byte_limit_is_a_conflict_without_persisting_the_job(layout):
    catalog, root_a, _ = layout
    fields = {f"text_{index}": {**PREFIX, "max_length": 512} for index in range(9)}
    install(catalog, "bulk", interaction={"job_fields": fields})
    store = provision(root_a, "bulk", {})
    sa, sb = AccountStorage(STORAGE_USER), AccountStorage(STORAGE_ADMIN)
    with tcp_server(sa.app) as url_a, tcp_server(sb.app) as url_b:
        settings = multiuser.MultiuserSettings.model_validate(config_for(layout, url_a, url_b))
        with TestClient(multiuser.create_multiuser_app(settings), base_url=ORIGIN) as client:
            path = LIST + "/bulk/jobs"
            oversized = {key: "🙂" * 512 for key in fields}
            reply = client.post(
                path, headers=auth(KEY_A), json={"request_id": ID, "payload": oversized}
            )
            assert reply.status_code == 409 and reply.json() == {"code": "json_too_large"}
            assert store.jobs() == []
            acceptable = {key: "z" * 512 for key in fields}
            reply = client.post(
                path, headers=auth(KEY_A), json={"request_id": ID, "payload": acceptable}
            )
            assert reply.status_code == 200 and reply.json() == {
                "request_id": ID,
                "state": "queued",
            }


def test_external_frontend_is_not_published_and_worker_errors_are_not_returned(enabled):
    client, stores, _, _ = enabled
    assert client.get(OTHER, headers=auth(KEY_A)).status_code == 200
    for headers in ({}, auth(KEY_A), auth(KEY_B)):
        assert (
            client.get(
                "/results/module-assets/unrelated_math/external.js", headers=headers
            ).status_code
            == 404
        )
        views = client.get("/v1/web-views", headers=headers).json()["modules"]
        assert "unrelated_math" not in {row["id"] for row in views}

    def bad_handler(request_id, payload, settings):
        raise RuntimeError(f"NOT FOR BROWSER {request_id} {payload} {settings}")

    assert submit(client, KEY_A, 2).status_code == 200
    assert stores["a"].run_once(bad_handler) is not None
    blocked = {"request_id": ID, "state": "blocked"}
    assert client.get(DIGEST + "/jobs/" + ID, headers=auth(KEY_A)).json() == blocked
    assert submit(client, KEY_A, 2).json() == blocked


def test_config_cli_checks_interaction_manifest_without_network(layout, monkeypatch, capsys):
    file = layout[0].parent / "config.json"
    file.write_text(json.dumps(config_for(layout, "http://127.0.0.1:1", "http://127.0.0.1:2")))
    file.chmod(0o600)

    def unexpected_app(*_args, **_kwargs):
        pytest.fail("check-multiuser should validate the catalog without constructing an app")

    monkeypatch.setattr(multiuser, "create_multiuser_app", unexpected_app)
    monkeypatch.setattr(sys, "argv", ["ear-api", "check-multiuser", "--config", str(file)])
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {"status": "configuration_valid"}
    install(layout[0], "invalid", interaction={"settings": {"secret_key": PREFIX}})
    assert main() != 0
    assert "secret_key" not in capsys.readouterr().err
