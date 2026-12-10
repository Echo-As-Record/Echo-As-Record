from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from ear_api.app import create_app
from ear_api.module_settings import ModuleSettingsChange, ModuleSettingsStore
from ear_api.upstream import GatewayError, Upstream
from fastapi.testclient import TestClient

from .conftest import ADMIN, headers, settings
from .test_model_settings import AdminWire

ROUTE = "/v1/settings/modules"
EXAMPLE = ROUTE + "/example_alpha"


def spec(kind, default, **kwargs):
    return {
        "type": kind,
        "label": "Test setting",
        "description": "Synthetic",
        "default": default,
        **kwargs,
    }


FIELDS = {
    "enabled": spec("boolean", False),
    "batch_size": spec("integer", 10, min=1, max=30),
    "interval": spec("number", 1.5, min=0.1, max=10),
    "device": spec("string", "device_a", min_length=1, max_length=20, apply="restart"),
    "source_token_ref": spec("credential_ref", None, apply="restart"),
}


@pytest.fixture
def settings_file(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    return private / "modules.json"


@pytest.fixture
def harness(settings_file):
    store = ModuleSettingsStore(settings_file)
    wire = AdminWire()
    config = settings("http://upstream.invalid", module_settings_file=settings_file)
    app = create_app(config, upstream=Upstream(config, httpx.MockTransport(wire.reply)))
    with TestClient(app) as http:
        yield store, wire, http


def test_host_registration_and_http_admin_round_trip(harness, settings_file):
    store, wire, client = harness
    host = store.bind("example_alpha")
    auth = headers(True)
    assert client.get(ROUTE, headers=auth).json() == {"modules": []}
    assert not settings_file.exists()
    initial = host.register(FIELDS)
    assert initial["stored"] == {key: field["default"] for key, field in FIELDS.items()}
    assert initial["revision"] == 1 and initial["effective_revision"] is None
    assert initial["restart_required"] and initial["effective"] is None
    assert initial["fields"]["batch_size"]["max"] == 30
    assert host.register(dict(reversed(list(FIELDS.items())))) == initial
    applied = host.acknowledge(1, restarted=True)
    assert applied["effective"] == initial["stored"]
    assert applied["effective_revision"] == 1 and not applied["restart_required"]
    assert client.get(EXAMPLE, headers=auth).json() == applied

    original_inode = settings_file.stat().st_ino
    live = {**initial["stored"], "batch_size": 12}
    live_put = client.put(EXAMPLE, headers=auth, json={"expected_revision": 1, "values": live})
    assert live_put.status_code == 200 and live_put.headers["cache-control"] == "no-store"
    assert live_put.json()["effective"] == initial["stored"]
    assert live_put.json()["revision"] == 2 and not live_put.json()["restart_required"]
    assert host.acknowledge(2)["effective"] == live

    desired = {**live, "device": "device_b", "source_token_ref": "env:EAR_TEST_SOURCE_TOKEN"}
    update = {"expected_revision": 2, "values": desired}
    saved = client.put(EXAMPLE, headers=auth, json=update)
    assert saved.status_code == 200 and saved.json()["restart_required"]
    assert saved.json()["effective_revision"] == 2 and saved.json()["effective"] == live
    assert saved.json()["revision"] == 3 and saved.json()["stored"] == desired
    assert client.put(EXAMPLE, headers=auth, json=update).json() == {
        "code": "module_settings_conflict"
    }
    same = client.put(EXAMPLE, headers=auth, json={**update, "expected_revision": 3})
    assert same.json() == saved.json()
    assert wire.calls == ["/v1/identity", "/v1/management/plugins"] * 6
    assert settings_file.stat().st_ino != original_inode
    assert stat.S_IMODE(settings_file.stat().st_mode) == 0o600
    assert list(settings_file.parent.iterdir()) == [settings_file]

    reopened = ModuleSettingsStore(settings_file).bind("example_alpha")
    assert reopened.register(FIELDS) == saved.json()
    for revision, code in [
        (2, "module_settings_conflict"),
        (3, "module_settings_restart_required"),
    ]:
        with pytest.raises(GatewayError, match=code):
            reopened.acknowledge(revision)
    assert reopened.acknowledge(3, restarted=True)["effective"] == desired
    assert reopened.acknowledge(3)["effective_revision"] == 3
    assert host.read() == reopened.read()


def test_namespace_and_schema_cannot_be_selected_by_consumer(harness, settings_file):
    store, _, client = harness
    alpha = store.bind("example_alpha")
    upload = store.bind("uploaded_recording")
    chat = store.bind("example_beta")
    alpha.register(FIELDS)
    upload.register({"enabled": spec("boolean", False)})
    chat.register({"enabled": spec("boolean", True)})
    before = settings_file.read_bytes()
    for call, kwargs in [
        (alpha.read, {"module_id": "example_beta"}),
        (alpha.register, {"module_id": "example_beta", "fields": FIELDS}),
        (alpha.acknowledge, {"module_id": "example_beta", "revision": 1}),
    ]:
        with pytest.raises(TypeError):
            call(**kwargs)
    with pytest.raises(ValueError):
        store.bind("example_beta/../example_alpha")
    with pytest.raises(GatewayError, match="module_settings_schema_conflict"):
        alpha.register({**FIELDS, "batch_size": spec("integer", 20)})
    assert before == settings_file.read_bytes()
    alpha.acknowledge(1, restarted=True)
    assert upload.read()["effective"] is None and chat.read()["effective"] is None
    assert "batch_size" not in chat.read()["stored"]
    # The Python capability surface has no HTTP counterpart, including for admins.
    auth = headers(True)
    for path in (EXAMPLE + "/register", EXAMPLE + "/acknowledge", ROUTE + "/self"):
        assert client.post(path, headers=auth, json={"module_id": "example_beta"}).status_code in (
            404,
            405,
        )
    assert client.get(ROUTE + "/not_registered", headers=auth).status_code == 404
    assert [m["module_id"] for m in client.get(ROUTE, headers=auth).json()["modules"]] == [
        "example_alpha",
        "example_beta",
        "uploaded_recording",
    ]


@pytest.mark.parametrize("method,path", [("GET", ROUTE), ("GET", EXAMPLE), ("PUT", EXAMPLE)])
def test_every_management_route_rechecks_admin_before_touching_store(
    harness, monkeypatch, method, path
):
    _, wire, client = harness
    monkeypatch.setattr(
        ModuleSettingsStore, "_locked", lambda *_a, **_k: pytest.fail("unexpected I/O")
    )
    kwargs = {"json": {"expected_revision": 1, "values": {}}} if method == "PUT" else {}
    for auth, status in [
        ({"X-Role": "admin", "X-Module-ID": "example_alpha"}, 401),
        (headers(), 403),
        ({"Cookie": "token=" + ADMIN}, 401),
        ([("authorization", "Bearer " + ADMIN)] * 2, 401),
    ]:
        assert client.request(method, path, headers=auth, **kwargs).status_code == status
    assert wire.calls == []
    wire.admin = False
    assert client.request(method, path, headers=headers(True), **kwargs).status_code == 403
    wire.revoked = True
    assert client.request(method, path, headers=headers(True), **kwargs).status_code == 401
    assert wire.calls == ["/v1/identity", "/v1/management/plugins", "/v1/identity"]


@pytest.mark.parametrize("mode", [None, "user", "admin"])
def test_opt_in_and_no_auth_never_exposes_management(settings_file, mode):
    config = settings(
        "http://upstream.invalid",
        public_origin="http://127.0.0.1",
        module_settings_file=settings_file if mode else None,
        test_no_auth=mode is not None,
        test_no_auth_role=mode or "user",
    )
    wire = AdminWire()
    with TestClient(
        create_app(config, upstream=Upstream(config, httpx.MockTransport(wire.reply))),
        base_url="http://127.0.0.1",
    ) as client:
        auth = {**headers(True), "Origin": "http://127.0.0.1"}
        assert client.get(ROUTE, headers=auth).status_code == 404
        assert client.get(EXAMPLE, headers=auth).status_code == 404
        assert client.put(EXAMPLE, headers=auth, json={}).status_code == 404
    assert not wire.calls and not settings_file.exists()


@pytest.mark.parametrize(
    "key,value",
    [
        ("batch_size", True),
        ("batch_size", 2.0),
        ("batch_size", "2"),
        ("batch_size", 31),
        ("interval", "1.2"),
        ("interval", False),
        ("interval", 0),
        ("enabled", 1),
        ("enabled", "false"),
        ("device", ""),
        ("device", "x" * 21),
        ("source_token_ref", "raw-credential-not-a-reference"),
        ("source_token_ref", "env:EAR_TOKEN?value=bad"),
        ("source_token_ref", {"env": "EAR_TOKEN", "value": "hidden"}),
        ("example_beta.enabled", True),
        ("unknown", True),
    ],
)
def test_strict_settings_reject_invalid_values_without_writing(harness, settings_file, key, value):
    store, _, client = harness
    stored = store.bind("example_alpha").register(FIELDS)["stored"]
    before = settings_file.read_bytes()
    reply = client.put(
        EXAMPLE,
        headers=headers(True),
        json={"expected_revision": 1, "values": {**stored, key: value}},
    )
    assert reply.status_code == 422 and reply.json() == {"code": "invalid_input"}
    assert settings_file.read_bytes() == before


@pytest.mark.parametrize(
    "fields",
    [
        {"a": spec("integer", False)},
        {"a": spec("boolean", False, min=0)},
        {"a": spec("integer", 1, min=2, max=1)},
        {"a": spec("integer", 1, min=1.0)},
        {"a": spec("number", 1, min=True)},
        {"a": spec("number", float("inf"))},
        {"a": spec("number", 1, max=10**30)},
        {"a": spec("string", "", min_length=1)},
        {"a": {"type": "string", "label": "a", "description": "b"}},
        {"api_key": spec("string", "raw")},
        {"source_token": spec("integer", 42)},
        {"a": spec("credential_ref", "raw-secret")},
        {"b.x": spec("boolean", True)},
        {"expected_revision": spec("boolean", True)},
        {"a": spec("string", "x", extra=True)},
    ],
)
def test_invalid_registration(settings_file, fields):
    with pytest.raises(ValueError):
        ModuleSettingsStore(settings_file).bind("example_beta").register(fields)
    assert not settings_file.exists()


def test_ingress_cas_and_authority_fields(harness):
    store, _, client = harness
    stored = store.bind("example_alpha").register(FIELDS)["stored"]
    auth = headers(True)
    good = {"expected_revision": 1, "values": stored}
    for extra in [
        {"expected_revision": True},
        {"expected_revision": "1"},
        {"module_id": "example_beta"},
        {"role": "admin"},
        {"effective": stored},
        {"values": {}},
    ]:
        assert client.put(EXAMPLE, headers=auth, json={**good, **extra}).status_code == 422
    assert client.get(EXAMPLE + "?module_id=example_beta", headers=auth).status_code == 422
    reply = client.put(EXAMPLE, headers={**auth, "Origin": "http://bad.invalid"}, json=good)
    assert reply.status_code == 403
    invalid = client.put(
        EXAMPLE,
        headers={**auth, "Content-Type": "application/json"},
        content='{"expected_revision":1,"expected_revision":2,"values":{}}',
    )
    assert invalid.status_code == 422
    with pytest.raises(ValueError):
        store.bind("example_alpha").acknowledge(True)
    assert store.get("example_alpha")["revision"] == 1


def test_concurrent_compare_and_swap_across_store_instances(settings_file):
    initial = ModuleSettingsStore(settings_file).bind("uploaded_recording").register(FIELDS)
    gate = Barrier(2, timeout=5)

    def writer(size):
        other = ModuleSettingsStore(settings_file)
        gate.wait()
        try:
            return other.update(
                "uploaded_recording",
                ModuleSettingsChange(
                    expected_revision=1, values={**initial["stored"], "batch_size": size}
                ),
            )["revision"]
        except GatewayError as exc:
            assert exc.code == "module_settings_conflict"
            return -1

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(writer, [11, 12])) == [-1, 2]
    assert ModuleSettingsStore(settings_file).get("uploaded_recording")["revision"] == 2


@pytest.mark.parametrize(
    "unsafe",
    [
        "file_mode",
        "dir_mode",
        "symlink",
        "dir_symlink",
        "hardlink",
        "fifo",
        "invalid_json",
        "truncated_state",
    ],
)
def test_unsafe_or_corrupt_file_is_not_reinitialized(settings_file: Path, unsafe: str):
    ModuleSettingsStore(settings_file).bind("example_beta").register(FIELDS)
    target = settings_file.with_name("other.json")
    if unsafe == "file_mode":
        settings_file.chmod(0o644)
    elif unsafe == "dir_mode":
        settings_file.parent.chmod(0o750)
    elif unsafe == "symlink":
        settings_file.rename(target)
        settings_file.symlink_to(target)
    elif unsafe == "dir_symlink":
        link = settings_file.parent.with_name("linked")
        link.symlink_to(settings_file.parent, target_is_directory=True)
        settings_file = link / settings_file.name
    elif unsafe == "hardlink":
        os.link(settings_file, target)
    elif unsafe == "fifo":
        settings_file.unlink()
        os.mkfifo(settings_file, 0o600)
    else:
        settings_file.write_text("{" if unsafe == "invalid_json" else '{"version":1}')
    store = ModuleSettingsStore(settings_file)
    with pytest.raises(GatewayError, match="module_settings_unavailable"):
        store.bind("example_beta").register(FIELDS)
    with pytest.raises(GatewayError, match="module_settings_unavailable"):
        store.list_modules()


def test_named_credential_is_reference_only(harness, settings_file):
    store, _, client = harness
    host = store.bind("example_alpha")
    host.register({"api_key": spec("credential_ref", None)})
    auth = headers(True)
    before = settings_file.read_bytes()
    rejected = client.put(
        EXAMPLE, headers=auth, json={"expected_revision": 1, "values": {"api_key": "raw-value"}}
    )
    assert rejected.json() == {"code": "invalid_input"}
    assert settings_file.read_bytes() == before
    accepted = client.put(
        EXAMPLE,
        headers=auth,
        json={"expected_revision": 1, "values": {"api_key": "env:EXAMPLE_KEY"}},
    )
    assert accepted.status_code == 200 and host.read()["stored"] == {"api_key": "env:EXAMPLE_KEY"}


def test_failed_replace_preserves_old_snapshot_and_cleans_temp(harness, settings_file, monkeypatch):
    store, _, client = harness
    host = store.bind("example_alpha")
    before = host.register(FIELDS)

    def unavailable(*_args, **_kwargs):
        raise OSError("private path for internal diagnostics")

    monkeypatch.setattr("ear_api.private_settings.os.replace", unavailable)
    reply = client.put(
        EXAMPLE,
        headers=headers(True),
        json={"expected_revision": 1, "values": {**before["stored"], "batch_size": 2}},
    )
    assert reply.status_code == 503 and reply.json() == {"code": "module_settings_unavailable"}
    assert list(settings_file.parent.iterdir()) == [settings_file]
    assert host.read() == before


def test_module_applies_settings_in_separate_process(settings_file):
    store = ModuleSettingsStore(settings_file)
    store.bind("example_beta").register({"enabled": spec("boolean", False)})
    store.update(
        "example_beta", ModuleSettingsChange(expected_revision=1, values={"enabled": True})
    )
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from pathlib import Path
import sys
from ear_api.module_settings import ModuleSettingsStore

binding = ModuleSettingsStore(Path(sys.argv[1])).bind("example_beta")
snapshot = binding.read()
assert snapshot["stored"] == {"enabled": True}
assert snapshot["effective"] is None
binding.acknowledge(snapshot["revision"])
""",
            str(settings_file),
        ],
        check=True,
        timeout=10,
    )
    assert store.get("example_beta")["effective_revision"] == 2
    assert store.get("example_beta")["effective"] == {"enabled": True}


def test_retired_settings_loaded_but_never_listed_or_operable(harness, settings_file):
    store, _, client = harness
    store.bind("example").register(FIELDS)
    state = json.loads(settings_file.read_bytes())
    retired = ("legacy_ear", "librechat", "collect_librechat")
    for key in retired:
        state["modules"][key] = state["modules"]["example"]
    settings_file.write_text(json.dumps(state))
    auth = headers(True)
    assert [row["module_id"] for row in client.get(ROUTE, headers=auth).json()["modules"]] == [
        "example"
    ]
    for key in retired:
        with pytest.raises(ValueError):
            store.bind(key)
        assert client.get(f"{ROUTE}/{key}", headers=auth).status_code == 404
        assert (
            client.put(
                f"{ROUTE}/{key}", headers=auth, json={"expected_revision": 1, "values": {}}
            ).status_code
            == 404
        )
