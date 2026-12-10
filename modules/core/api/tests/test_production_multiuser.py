"""First production gate, using synthetic records and independent loopback Storage fakes."""

from __future__ import annotations

import io
import wave

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.module_center import ModuleCenter
from ear_api.module_manifests import discover_installed_modules
from ear_api.multiuser import MultiuserSettings, create_multiuser_app
from ear_contracts import new_id
from ear_contracts.location_upload import LocationUpload
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import ADMIN, STORAGE_ADMIN, STORAGE_USER, FakeStorage, tcp_server
from .test_location_upload import BODY, GPS_ID
from .test_multiuser import KEY_A, KEY_B, ORIGIN, AccountStorage, auth, configuration

OTHER_STORAGE = "b" * 43
GPS_A = "g" * 43
GPS_B = "h" * 43
LOCATION = "/v1/location-uploads"
CENTER = "/v1/module-center"
NEUTRAL = {"multiuser": True, "test_no_auth": False}


def production_config(*urls):
    cfg = configuration(*urls)
    cfg["mode"] = "production"
    owner, new = cfg["accounts"]
    owner["bindings"].append(
        {"subject": "operator", "role": "admin", "token": ADMIN, "storage_token": STORAGE_ADMIN}
    )
    new["bindings"][0]["storage_token"] = OTHER_STORAGE
    return cfg


def gps(lane, token):
    lane.update(
        location_upload_owner=lane["bindings"][0]["subject"],
        location_upload_storage_token=token,
    )


class ProductionStorage(AccountStorage):
    def __init__(self, credential, gps_token, *, admin=False):
        self.gps_token = gps_token
        self.admin = admin
        self.location = {}
        super().__init__(credential)

    def auth(self, request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        allowed = {self.credential, STORAGE_ADMIN} if self.admin else {self.credential}
        return token if token in allowed and token not in self.revoked else None

    def bind(self):
        @self.app.get("/v1/management/plugins")
        async def plugins(request: Request):
            token = self.auth(request)
            self.requests.append((request.method, "v1/management/plugins", token))
            if token != STORAGE_ADMIN or not self.upstream_admin:
                return Response(status_code=403)
            return JSONResponse({"codec": 1, "items": [], "next_after": None})

        @self.app.api_route("/v1/location-intake", methods=["GET", "POST"])
        @self.app.get("/v1/location-intake/{identifier}")
        async def location(request: Request, identifier: str | None = None):
            if request.headers.get("authorization") != f"Bearer {self.gps_token}":
                return Response(status_code=403)
            self.requests.append((request.method, request.url.path.lstrip("/"), self.gps_token))
            if request.method == "POST":
                upload = LocationUpload.model_validate(await request.json())
                points = upload.preview()["points"]
                receipt = {"id": upload.id, "state": "accepted", "point_count": len(points)}
                self.location[upload.id] = (receipt, points)
                return JSONResponse(receipt, status_code=201)
            if identifier is None:
                return JSONResponse(
                    {
                        "items": [
                            dict(r, received_at="2026-11-21T01:01:02Z")
                            for r, _ in self.location.values()
                        ]
                    }
                )
            if identifier not in self.location:
                return JSONResponse({"code": "not_found"}, status_code=404)
            r, points = self.location[identifier]
            return JSONResponse(dict(r, points=[dict(p, place_label=None) for p in points]))

        FakeStorage.bind(self)


@pytest.fixture
def production(tmp_path, monkeypatch):
    owner = ProductionStorage(STORAGE_USER, GPS_A, admin=True)
    new = ProductionStorage(OTHER_STORAGE, GPS_B)
    private = tmp_path / "model"
    private.mkdir(mode=0o700)
    model = private / "model.json"
    model.write_text('{"model":"stock/default","revision":1}')
    model.chmod(0o600)
    broker_dir = tmp_path / "broker"
    broker_dir.mkdir()
    (broker_dir / "module-center-state.json").write_text(
        '{"version":3,"recording_upload_enabled":true,'
        '"location_upload_enabled":true,"location_upload_revision":1}'
    )
    calls = []

    def broker_request(_center, payload):
        assert owner.requests[-1] == ("GET", "v1/management/plugins", STORAGE_ADMIN)
        calls.append(payload)
        return (
            {"modules": []}
            if payload["op"] == "list"
            else {
                "id": payload["id"],
                "category": "preprocessing",
                "enabled": payload["enabled"],
                "revision": 2,
                "state": "stopped",
                "pending": False,
            }
        )

    monkeypatch.setattr(ModuleCenter, "_request", broker_request)
    with tcp_server(owner.app) as left, tcp_server(new.app) as right:
        config = production_config(left, right)
        a, b = config["accounts"]
        gps(a, GPS_A)
        gps(b, GPS_B)
        a.update(
            recording_intake_root=str(tmp_path / "owner-spool"),
            recording_intake_owner=a["bindings"][0]["subject"],
            source_evidence_read=True,
            model_settings_file=str(model),
            module_center_directory=str(broker_dir),
            authenticated_module_center=True,
        )
        # Even a locally discoverable, packaged-looking non-stock ID is not admitted.
        catalog = discover_installed_modules()
        monkeypatch.setattr(
            "ear_api.multiuser.discover_installed_modules",
            lambda: {**catalog, "recording_demo": catalog["recording_upload"]},
        )
        with TestClient(
            create_multiuser_app(MultiuserSettings.model_validate(config)), base_url=ORIGIN
        ) as web:
            yield web, owner, new, calls


def test_capabilities_and_business_reads_are_lane_scoped(production):
    web, owner, new, calls = production
    assert web.get("/v1/session").json() == NEUTRAL
    assert web.get("/v1/session", headers=auth(ADMIN)).json() == NEUTRAL
    assert owner.requests == new.requests == calls == []
    assert web.get("/v1/session", headers=auth(KEY_A)).json() == {
        **NEUTRAL,
        "source_evidence_read": True,
        "recording_upload": True,
        "location_upload": True,
        "module_center": True,
    }
    assert web.get("/v1/session", headers=auth(KEY_B)).json() == {
        **NEUTRAL,
        "location_upload": True,
    }
    for token, role in ((KEY_A, "user"), (KEY_B, "user"), (ADMIN, "admin")):
        assert web.get("/v1/me", headers=auth(token)).json()["role"] == role
    for token in (None, KEY_A, KEY_B, ADMIN):
        headers = auth(token) if token else {}
        groups = web.get("/v1/settings/navigation", headers=headers).json()["groups"]
        items = {item["id"] for group in groups for item in group["items"]}
        assert ("model-gateway" in items) == (token == KEY_A)
        assert ("preprocessing-modules" in items) == (token == KEY_A)
        visible = {v["id"] for v in web.get("/v1/web-views", headers=headers).json()["modules"]}
        assert {"activity_notes", "sequential_records"} <= visible
        assert ("recording_upload" in visible) == (token == KEY_A)
        assert ("location_upload" in visible) == (token in (KEY_A, KEY_B))
        assert "recording_demo" not in visible
    record = new_id()
    owner.seed((record,), "synthetic-owner")
    path = f"/v1/records/activity/{record}"
    assert web.get(path, headers=auth(KEY_A)).json()["payload"]["title_md"] == "synthetic-owner-0"
    before = list(owner.requests)
    assert web.get(path, headers=auth(KEY_B)).json() == {"code": "not_found"}
    assert web.get(path, headers=auth(ADMIN)).status_code == 403
    assert owner.requests == before
    owner.revoked.add(STORAGE_USER)
    for path in ("/v1/session", "/v1/settings/navigation", "/v1/web-views"):
        assert web.get(path, headers=auth(KEY_A)).status_code == 401
    assert not calls


def test_application_apis_stay_available_without_account_controls(production):
    web, owner, new, _ = production
    owner.seed((new_id(),), "synthetic-owner")
    new.seed((new_id(),), "synthetic-other")
    params = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z", "kind": "audio_ref"}
    for key, marker in ((KEY_A, "synthetic-owner"), (KEY_B, "synthetic-other")):
        reply = web.get("/v1/timeline", headers=auth(key))
        assert reply.status_code == 200
        assert reply.json()["items"][0]["payload"]["title_md"] == f"{marker}-0"
        assert web.get("/v1/source-timeline", params=params, headers=auth(key)).status_code == 200


def test_admin_grants_origin_and_closed_routes(production):
    web, owner, new, broker = production
    model = "/v1/settings/model"
    change = {"model": "stock/updated", "revision": 1}
    module_change = {"enabled": False, "expected_revision": 1}
    operator = {**auth(ADMIN), "Origin": ORIGIN}
    for method, path, params in (
        ("GET", CENTER, {}),
        ("PUT", CENTER + "/recording_upload", {"json": module_change}),
        ("GET", model, {}),
        ("PUT", model, {"json": change}),
        ("GET", "/v1/plugins", {}),
        ("GET", "/v1/management/results", {}),
        ("POST", "/v1/management/requests", {"json": {}}),
    ):
        assert web.request(method, path, **params).status_code == 401
        for key in (KEY_A, KEY_B):
            assert web.request(method, path, headers=auth(key), **params).status_code == 403
    for path in ("/v1/timeline", "/v1/recording-uploads", LOCATION, "/health/ready"):
        assert web.get(path, headers=auth(ADMIN)).status_code == 403
    for path in (
        "/v1/user-modules",
        "/v1/settings/module-controls",
        "/v1/settings/account-model",
        "/v1/module-tasks/claim",
        "/v1/actions/no/execution",
        "/results/module-assets/recording_demo/recording.js",
    ):
        assert web.get(path, headers=auth(KEY_A)).status_code == 404
    assert web.post("/v1/module-tasks/claim", headers=auth(KEY_A), json={}).status_code == 404
    assert web.get("/health/ready").status_code == 401
    assert web.get("/health/live", headers={"Host": "127.0.0.1:8086"}).status_code == 403
    assert web.get("/health/ready", headers={"Host": "127.0.0.1:8086"}).status_code == 403
    assert web.post("/v1/management/requests", headers=operator, json={}).json() == {
        "code": "production_operation_disabled"
    }
    for wrong in (
        {},
        {"Origin": "http://localhost:18286"},
        {"Host": "other.invalid", "Origin": ORIGIN},
    ):
        h = {**auth(ADMIN), **wrong}
        assert web.put(model, headers=h, json=change).status_code == 403
        assert (
            web.put(CENTER + "/recording_upload", headers=h, json=module_change).status_code == 403
        )
    assert not owner.requests and not new.requests and not broker
    owner.upstream_admin = False  # Identity still succeeds; Storage directory denies authority.
    assert web.get(CENTER, headers=operator).status_code == 403
    assert (
        web.put(CENTER + "/recording_upload", headers=operator, json=module_change).status_code
        == 403
    )
    assert web.get(model, headers=operator).status_code == 403
    assert not broker
    owner.upstream_admin = True
    assert web.get("/v1/plugins", headers=operator).json() == {"items": [], "next_after": None}
    assert web.get(model, headers=operator).json() == change | {"model": "stock/default"}
    assert web.put(model, headers=operator, json=change).json() == change | {"revision": 2}
    listed = web.get(CENTER, headers=operator)
    assert listed.status_code == 200
    assert "recording_demo" not in {row["id"] for row in listed.json()["modules"]}
    assert (
        web.put(CENTER + "/recording_upload", headers=operator, json=module_change).status_code
        == 200
    )
    assert [op["op"] for op in broker] == ["list", "set"]
    assert not new.requests


def test_gps_confirmation_and_reads_stay_scoped(production):
    web, owner, new, _ = production
    h = {**auth(KEY_A), "Origin": ORIGIN}
    assert web.post(LOCATION, headers=auth(KEY_A), json=BODY).status_code == 403
    assert web.post(LOCATION, headers=h, json=BODY).json() == {
        "code": "location_confirmation_required"
    }
    duplicate = [
        *h.items(),
        ("X-Location-Upload-Confirm", "true"),
        ("x-location-upload-confirm", "true"),
    ]
    assert web.post(LOCATION, headers=duplicate, json=BODY).status_code == 422
    assert owner.requests == new.requests == []
    assert web.post(LOCATION + "/preview", headers=h, json=BODY).json()["point_count"] == 1
    assert {entry[1] for entry in owner.requests} == {"v1/identity"}
    result = web.post(LOCATION, headers={**h, "X-Location-Upload-Confirm": "true"}, json=BODY)
    assert result.status_code == 202 and result.json()["id"] == GPS_ID
    detail = f"{LOCATION}/{GPS_ID}"
    assert web.get(detail, headers=auth(KEY_A)).json()["points"][0]["place_label"] is None
    assert web.get(LOCATION, headers=auth(KEY_A)).json()["items"][0]["id"] == GPS_ID
    before = list(owner.requests)
    assert web.get(LOCATION, headers=auth(KEY_B)).json() == {"items": [], "enabled": True}
    assert web.get(detail, headers=auth(KEY_B)).status_code == 404
    assert web.get(detail, headers=auth(ADMIN)).status_code == 403
    assert web.get(detail, headers=auth(GPS_A)).status_code == 401
    assert owner.requests == before
    assert {token for _, path, token in before if path.startswith("v1/location-intake")} == {GPS_A}
    assert {token for _, _, token in new.requests} == {OTHER_STORAGE, GPS_B}

    second = web.post(
        LOCATION,
        headers={**auth(KEY_B), "Origin": ORIGIN, "X-Location-Upload-Confirm": "true"},
        json=BODY,
    )
    assert second.status_code == 202 and second.json()["id"] == GPS_ID
    assert owner.requests == before


def test_operator_and_new_lane_cannot_read_owner_spool(production, tmp_path):
    web, owner, new, _ = production
    RecordingIntake(tmp_path / "owner-spool").arm_new_uploads()
    wav = io.BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0" * 128_000)
    route = "/v1/recording-uploads"
    upload = {
        "Origin": ORIGIN,
        "Content-Type": "audio/wav",
        "X-Recording-Started-At": "2026-01-01T00:00:00Z",
    }
    assert (
        web.post(route, headers={**auth(ADMIN), **upload}, content=wav.getvalue()).status_code
        == 403
    )
    assert owner.requests == new.requests == []
    accepted = web.post(route, headers={**auth(KEY_A), **upload}, content=wav.getvalue())
    assert accepted.status_code == 202
    receipt = f"{route}/{accepted.json()['id']}"
    assert web.get(receipt, headers=auth(KEY_A)).json()["state"] == "queued"
    before = list(owner.requests)
    assert web.get(receipt, headers=auth(KEY_B)).status_code == 404
    assert web.get(receipt, headers=auth(ADMIN)).status_code == 403
    assert owner.requests == before and not new.requests


@pytest.mark.parametrize(
    "case",
    [
        "unrecognized-mode",
        "nonloopback",
        "no-auth",
        "no-auth-admin",
        "no-auth-model",
        "second-admin",
        "admin-without-user",
        "two-users",
        "duplicate-subject",
        "storage-alias",
        "gps-vs-user-api",
        "gps-vs-admin-storage",
        "gps-vs-gps",
        "interaction-catalog",
        "interaction-roots",
        "interaction-caller",
        "external-catalog",
        "external-runtime",
        "action-execution",
        "broker-without-opt-in",
        "broker-without-admin",
        "broker-flag-without-dir",
        "settings-without-admin",
    ],
)
def test_production_config_rejects_unsafe_modes_grants_and_collisions(tmp_path, case):
    cfg = production_config("http://127.0.0.1:9010", "http://127.0.0.1:9011")
    a, b = cfg["accounts"]
    operator = a["bindings"][1]
    if case == "unrecognized-mode":
        cfg["mode"] = "prod"
    elif case == "nonloopback":
        a["public_origin"] = b["public_origin"] = "https://example.invalid"
    elif case in {"no-auth", "no-auth-admin", "no-auth-model"}:
        a["test_no_auth"] = True
        if case != "no-auth":
            a["test_no_auth_role"] = "admin"
        if case == "no-auth-model":
            a.update(test_no_auth_model_settings=True, model_settings_file=str(tmp_path / "model"))
    elif case in {"second-admin", "two-users"}:
        b["bindings"].append(
            {
                **operator,
                "subject": "other",
                "token": "X" * 43,
                "storage_token": "Y" * 43,
                "role": "admin" if case == "second-admin" else "user",
            }
        )
    elif case == "admin-without-user":
        a["bindings"] = [operator]
    elif case == "duplicate-subject":
        b["bindings"][0]["subject"] = operator["subject"]
    elif case == "storage-alias":
        b["storage_url"] = "http://[::ffff:127.0.0.1]:9010/"
    elif case == "gps-vs-user-api":
        gps(b, KEY_A)
    elif case == "gps-vs-admin-storage":
        gps(b, STORAGE_ADMIN)
    elif case == "gps-vs-gps":
        gps(a, GPS_A)
        gps(b, GPS_A)
    elif case == "interaction-catalog":
        cfg["interaction_catalog_directory"] = str(tmp_path)
    elif case == "interaction-roots":
        cfg["interaction_roots"] = {}
    elif case == "interaction-caller":
        cfg["interaction_callers"] = [
            {
                "subject": a["bindings"][0]["subject"],
                "token": "T" * 43,
                "module_id": "recording_demo",
            }
        ]
    elif case == "external-catalog":
        a["external_modules_directory"] = str(tmp_path)
    elif case == "external-runtime":
        a.update(
            external_modules_directory=str(tmp_path / "packages"),
            external_modules_runtime_directory=str(tmp_path / "runtime"),
        )
        (tmp_path / "packages").mkdir()
        (tmp_path / "runtime").mkdir()
    elif case == "action-execution":
        a["execution_action_v2"] = True
    elif case == "broker-without-opt-in":
        a["module_center_directory"] = str(tmp_path)
    elif case == "broker-without-admin":
        b.update(authenticated_module_center=True, module_center_directory=str(tmp_path))
    elif case == "broker-flag-without-dir":
        a["authenticated_module_center"] = True
    elif case == "settings-without-admin":
        b["model_settings_file"] = str(tmp_path / "model.json")
    with pytest.raises(ValidationError) as err:
        MultiuserSettings.model_validate(cfg)
    assert all(value not in str(err.value) for value in (KEY_A, KEY_B, ADMIN, GPS_A, STORAGE_ADMIN))


@pytest.mark.parametrize(
    "case",
    [
        "settings-in-spool",
        "settings-symlink",
        "settings-hardlink",
        "settings-in-broker",
        "same-settings",
        "broker-in-spool",
    ],
)
def test_production_rejects_cross_lane_path_aliases(tmp_path, case):
    cfg = production_config()
    a, b = cfg["accounts"]
    spool = tmp_path / "new-spool"
    spool.mkdir()
    broker = tmp_path / "broker"
    broker.mkdir()
    b["recording_intake_root"] = str(spool)
    a.update(authenticated_module_center=True, module_center_directory=str(broker))
    model = tmp_path / "model.json"
    if case == "settings-in-spool":
        model = spool / "model.json"
    elif case == "settings-symlink":
        model.symlink_to(spool / "model.json")
    elif case == "settings-hardlink":
        sibling = spool / "model.json"
        sibling.touch()
        model.hardlink_to(sibling)
    elif case == "settings-in-broker":
        model = broker / "model.json"
    elif case == "same-settings":
        a["module_settings_file"] = str(model)
    elif case == "broker-in-spool":
        a["module_center_directory"] = str(spool / "broker")
    a["model_settings_file"] = str(model)
    with pytest.raises(ValidationError):
        MultiuserSettings.model_validate(cfg)


def test_no_operator_or_gps_is_valid_when_privileged_features_are_off():
    cfg = configuration()
    cfg["mode"] = "production"
    assert MultiuserSettings.model_validate(cfg).mode == "production"
    del cfg["mode"]
    assert MultiuserSettings.model_validate(cfg).mode == "preview"


def test_formal_topology_does_not_require_broker_listing(tmp_path, monkeypatch):
    import os

    from ear_api.interaction_paths import require_disjoint_settings

    broker = tmp_path / "lookup-only"
    broker.mkdir()
    broker.chmod(0o711)
    original = os.open

    def open_without_listing(path, flags, *args, **kwargs):
        if path == broker.name and flags & os.O_DIRECTORY and not flags & os.O_PATH:
            raise PermissionError("directory listing denied")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_without_listing)
    require_disjoint_settings([], None, [broker], [])
