"""Independent GPS routes and the deployed owner boundary; synthetic wire only."""

from __future__ import annotations

import json

import httpx
import pytest
from ear_api.app import create_app
from ear_api.client_support.paths import LOCATION_RECEIPTS
from ear_api.module_center import ModuleCenter
from ear_api.upstream import Upstream
from ear_contracts.location_upload import LocationUpload
from fastapi.testclient import TestClient

from .conftest import STORAGE_USER, headers, settings

PATH = "/v1/location-uploads"
ORIGIN = "http://testserver"
GPS_TOKEN = "g" * 43
BODY = {"points": [{"sampled_at": "1960-11-20T18:01:02-07:00", "latitude": 1, "longitude": -0.0}]}
GPS_ID = LocationUpload.model_validate(BODY).id
POST = {**headers(), "Origin": ORIGIN, "X-Location-Upload-Confirm": "true"}
CONFIG = {"location_upload_owner": "owner", "location_upload_storage_token": GPS_TOKEN}


def make_wire(calls: list, *, corrupt=False, revoked=False):
    def serve(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/identity":
            assert req.headers["authorization"] != f"Bearer {GPS_TOKEN}"
            if revoked and req.headers["authorization"] == f"Bearer {STORAGE_USER}":
                return httpx.Response(401)
            return httpx.Response(200, json={"codec": 1, "module": "api"})
        assert req.headers["authorization"] == f"Bearer {GPS_TOKEN}"
        assert req.url.path.startswith("/v1/location-intake")
        summary = {"id": GPS_ID, "state": "accepted", "point_count": 1}
        if req.method == "POST":
            assert json.loads(req.content) == BODY
            if corrupt:
                summary["internal"] = "unexpected"
            return httpx.Response(201, json=summary)
        if req.url.path.endswith(GPS_ID):
            return httpx.Response(
                200,
                json={
                    **summary,
                    "points": [
                        {
                            **BODY["points"][0],
                            "sampled_at": "1960-11-21T01:01:02Z",
                            "place_label": None,
                        }
                    ],
                },
            )
        if req.url.path == "/v1/location-intake":
            return httpx.Response(
                200, json={"items": [{**summary, "received_at": "2026-11-21T01:01:02Z"}]}
            )
        return httpx.Response(404, json={"code": "not_found"})

    return httpx.MockTransport(serve)


def test_preview_confirmation_owner_and_projection():
    calls: list = []
    cfg = settings("http://storage.invalid", **CONFIG)
    with TestClient(create_app(cfg, upstream=Upstream(cfg, make_wire(calls)))) as http:
        assert (
            http.post(PATH, headers={**headers(), "Origin": ORIGIN}, json=BODY).status_code == 422
        )
        assert not calls
        result = http.post(PATH + "/preview", headers={**headers(), "Origin": ORIGIN}, json=BODY)
        assert result.status_code == 200, result.text
        assert result.json() == {
            "point_count": 1,
            "points": [{"sampled_at": "1960-11-21T01:01:02Z", "latitude": 1, "longitude": 0}],
        }
        assert all(path == "/v1/identity" for _, path in calls)
        assert (
            http.post(PATH, headers={**POST, **headers(admin=True)}, json=BODY).status_code == 403
        )
        result = http.post(PATH, headers=POST, json=BODY)
        assert result.status_code == 202, result.text
        assert result.json() == {"id": GPS_ID, "state": "accepted", "point_count": 1}
        listing = http.get(PATH, headers=headers()).json()
        assert listing["enabled"] is True and listing["items"][0]["id"] == GPS_ID
        detail = http.get(PATH + "/" + GPS_ID, headers=headers())
        assert detail.status_code == 200, detail.text
        assert detail.json()["points"][0]["place_label"] is None
        assert detail.headers["cache-control"] == "no-store"
        assert http.get(LOCATION_RECEIPTS, headers=headers()).json() == listing
        assert http.get(LOCATION_RECEIPTS + "/" + GPS_ID, headers=headers()).json() == detail.json()
        assert http.get(LOCATION_RECEIPTS, headers=headers(admin=True)).status_code == 403
        assert (
            http.get(LOCATION_RECEIPTS, headers=headers() | {"Host": "foreign.invalid"}).status_code
            == 403
        )
        assert http.post(LOCATION_RECEIPTS, headers=POST, json=BODY).status_code == 405
        assert sum(method == "POST" for method, _ in calls) == 1


@pytest.mark.parametrize("route", [PATH, PATH + "/preview"])
@pytest.mark.parametrize(
    "change",
    [
        {"Origin": "https://wrong.invalid"},
        {"Origin": ""},
        {"Host": "wrong.invalid"},
        {"Sec-Fetch-Site": "same-site"},
    ],
)
def test_strict_same_origin_for_both_posts(route, change):
    cfg = settings("http://storage.invalid", **CONFIG)
    with TestClient(create_app(cfg)) as http:
        assert http.post(route, headers={**POST, **change}, json=BODY).status_code == 403
        assert http.post(route, headers=headers(), json=BODY).status_code == 403


@pytest.mark.parametrize(
    "change",
    [
        {"sampled_at": "2000-01-01T00:00:00"},
        {"sampled_at": "2000-01-01T00:00:00-00:00"},
        {"latitude": -91},
        {"longitude": 181},
        {"latitude": True},
        {"longitude": "0"},
        {"id": GPS_ID},
    ],
)
def test_closed_strict_input(change):
    cfg = settings("http://storage.invalid", **CONFIG)
    with TestClient(create_app(cfg)) as http:
        body = {"points": [BODY["points"][0] | change]}
        assert http.post(PATH, headers=POST, json=body).status_code == 422


def test_duplicate_keys_oversized_payload_and_duplicate_points():
    cfg = settings("http://storage.invalid", **CONFIG, max_body_bytes=1024)
    with TestClient(create_app(cfg)) as http:
        assert http.post(PATH, headers=POST, json={"points": BODY["points"] * 2}).status_code == 422
        h = {**POST, "Content-Type": "application/json"}
        assert http.post(PATH, headers=h, content=b'{"points":[],"points":[]}').status_code == 422
        assert http.post(PATH, headers=h, content=b" " * 1025).status_code == 413


def test_auth_revocation_and_unknown_response_no_client_replay():
    cfg = settings("http://storage.invalid", **CONFIG)
    calls: list = []
    with TestClient(
        create_app(cfg, upstream=Upstream(cfg, make_wire(calls, revoked=True)))
    ) as http:
        assert http.post(PATH, headers=POST, json=BODY).status_code == 401
        assert http.get(PATH, headers=headers()).status_code == 401
        assert all(path == "/v1/identity" for _, path in calls)
    with TestClient(
        create_app(cfg, upstream=Upstream(cfg, make_wire(calls, corrupt=True)))
    ) as http:
        response = http.post(PATH, headers=POST, json=BODY)
        assert response.status_code == 503
        assert response.json() == {"code": "location_admission_unknown_check_receipts"}
        assert sum(method == "POST" for method, _ in calls) == 1


def test_default_off_and_policy_off_preserves_receipts(tmp_path, monkeypatch):
    cfg = settings("http://storage.invalid")
    with TestClient(create_app(cfg)) as http:
        assert http.get(PATH, headers=headers()).json() == {"items": [], "enabled": False}
        assert http.post(PATH, headers=POST, json=BODY).status_code == 503
    monkeypatch.setattr(
        ModuleCenter, "policy_enabled", lambda self, module: module != "location_upload"
    )
    cfg = settings(
        "http://storage.invalid",
        **CONFIG,
        module_center_directory=tmp_path,
        test_no_auth=True,
        test_no_auth_role="admin",
        public_origin="http://localhost",
    )
    calls: list = []
    with TestClient(
        create_app(cfg, upstream=Upstream(cfg, make_wire(calls))), base_url="http://localhost"
    ) as http:
        assert (
            http.post(PATH, headers={**POST, "Origin": "http://localhost"}, json=BODY).status_code
            == 503
        )
        assert http.get(PATH + "/" + GPS_ID).status_code == 200
        listing = http.get(PATH).json()
        assert listing["enabled"] is False and listing["items"][0]["id"] == GPS_ID
        assert all(method == "GET" for method, _ in calls)
