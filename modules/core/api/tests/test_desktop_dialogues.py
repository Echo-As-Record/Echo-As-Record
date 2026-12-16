"""Desktop dialogue intake is account-bound and forwards only visible evidence."""

import json

import httpx
import pytest
from ear_api.app import create_app
from ear_api.upstream import Upstream
from fastapi.testclient import TestClient

from .conftest import STORAGE_USER, headers, settings

PATH = "/v1/desktop-dialogues"
POST = {**headers(), "Origin": "http://testserver"}
CONFIG = {"dialogue_upload_owner": "owner", "dialogue_upload_storage_token": "g" * 43}
BODY = {
    "source_id": "codex:" + "a" * 64,
    "kind": "text",
    "revision": 1,
    "text": "几点看房？",
    "event_start": "2026-01-01T01:00:00Z",
    "event_end": "2026-01-01T01:00:00Z",
}


def test_channel_and_receipt():
    calls = []

    def wire(req):
        if req.url.path == "/v1/identity":
            assert req.headers["authorization"] != "Bearer " + "g" * 43
            return httpx.Response(200, json={"codec": 1, "module": "api"})
        assert req.url.path == "/v1/source-evidence" and req.method == "POST"
        assert req.headers["authorization"] == "Bearer " + "g" * 43
        assert req.headers["X-Ear-Source-Channel"] == "desktop_dialogue"
        calls.append(json.loads(req.content))
        outcome = ["written", "deduplicated", "wrong", "wrong"][len(calls) - 1]
        return httpx.Response(
            [201, 200, 201, 409][len(calls) - 1],
            json={"id": "01950000-0000-7000-8000-000000000001", "outcome": outcome, "private": 1},
        )

    cfg = settings("http://storage.invalid", **CONFIG)
    with TestClient(create_app(cfg, upstream=Upstream(cfg, httpx.MockTransport(wire)))) as client:
        assert client.get("/v1/session").json()["desktop_dialogues"]
        for update in [
            {"source_id": "bad"},
            {"revision": 2},
            {"channel": "other"},
            {"kind": "tool"},
            {"event_end": "2026-01-02T01:00:00Z"},
            {"text": "字" * 64001},
        ]:
            assert client.post(PATH, headers=POST, json=BODY | update).status_code == 422
        for auth, status in [
            (headers(), 403),
            ({"Origin": POST["Origin"]}, 401),
            (POST | headers(admin=True), 403),
            (POST | {"Origin": "https://other.invalid"}, 403),
        ]:
            assert client.post(PATH, headers=auth, json=BODY).status_code == status
        assert not calls
        for status in [201, 200, 502, 409]:
            body = BODY | {"source_id": "claude:" + "b" * 64, "text": "字" * 64000}
            reply = client.post(PATH, headers=POST, json=body)
            assert reply.status_code == status, reply.text
            assert calls[-1] == body
            assert "private" not in reply.text


def test_requires_dedicated_token():
    with pytest.raises(ValueError):
        settings(
            "http://storage.invalid", **(CONFIG | {"dialogue_upload_storage_token": STORAGE_USER})
        )
    with TestClient(create_app(settings("http://storage.invalid"))) as client:
        assert client.post(PATH, headers=POST, json=BODY).status_code == 404


def test_production_lane_selection():
    from ear_api.multiuser import MultiuserSettings, create_multiuser_app
    from fastapi import Request
    from fastapi.responses import JSONResponse

    from .conftest import ADMIN, tcp_server
    from .test_multiuser import KEY_A, KEY_B, ORIGIN, auth
    from .test_production_multiuser import (
        GPS_A,
        OTHER_STORAGE,
        ProductionStorage,
        production_config,
    )

    left = ProductionStorage(STORAGE_USER, GPS_A, admin=True)
    right = ProductionStorage(OTHER_STORAGE, GPS_A)
    received = []

    @left.app.post("/v1/source-evidence")
    async def record(request: Request):
        received.append(request.headers["authorization"])
        return JSONResponse(
            {"id": "01950000-0000-7000-8000-000000000001", "outcome": "written"}, status_code=201
        )

    # Place the explicit endpoint before FakeStorage's catch-all.
    left.app.router.routes.insert(0, left.app.router.routes.pop())
    with tcp_server(left.app) as a, tcp_server(right.app) as b:
        cfg = production_config(a, b)
        first = cfg["accounts"][0]
        first.update(dialogue_upload_owner="preview-a", dialogue_upload_storage_token=OTHER_STORAGE)
        with pytest.raises(ValueError):
            MultiuserSettings.model_validate(cfg)
        first["dialogue_upload_storage_token"] = "w" * 43
        app = create_multiuser_app(MultiuserSettings.model_validate(cfg))
        with TestClient(app, base_url=ORIGIN) as client:
            assert "desktop_dialogues" not in client.get("/v1/session").json()
            for bearer in (KEY_B, ADMIN):
                reply = client.post(PATH, headers=auth(bearer) | {"Origin": ORIGIN}, json=BODY)
                assert reply.status_code in (403, 404)
            assert not received
            reply = client.post(PATH, headers=auth(KEY_A) | {"Origin": ORIGIN}, json=BODY)
            assert reply.status_code == 201, reply.text
            assert received == ["Bearer " + "w" * 43]
