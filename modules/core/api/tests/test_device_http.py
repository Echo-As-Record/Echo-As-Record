"""Device pairing separates the native invitation and authenticated account realms."""

import json

import pytest
from ear_api import multiuser
from fastapi.testclient import TestClient
from pydantic import SecretStr

from .test_dynamic_accounts import C, D
from .test_dynamic_accounts import terminals as terminals
from .test_external_https_origin import PUBLIC, enable_external
from .test_managed_accounts_http import private
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import ORIGIN, auth

ENDPOINT = "a" * 64
TICKET = "synthetic-non-secret-token-for-tests"


class NoAdminCalls:
    async def get_admin_settings(self) -> dict:
        raise AssertionError("unexpected admin read")

    async def set_admin_settings(self, body: dict) -> dict:
        raise AssertionError("unexpected admin write")

    async def check_admin_settings(self) -> dict:
        raise AssertionError("unexpected admin check")


class Exchange(NoAdminCalls):
    started = False
    closed = False

    async def start(self):
        self.started = True

    async def close(self):
        self.closed = True

    async def list_materials(self, account, before):
        return {"items": [], "next_before": None}

    async def originals(self, account, request) -> dict:
        raise AssertionError("unexpected original access")

    async def list_devices(self, account):
        return [{"device_id": account + "-device", "name": account}]

    async def create_invitation(self, account, *, device_type="phone"):
        self.invited = (account, device_type)
        return {
            "link": f"ear-device-pair:?origin={PUBLIC}&token={account}-{TICKET}",
            "expires_at": 1,
        }

    async def revoke(self, account, device_id):
        return device_id == account + "-device"

    async def redeem(self, token, endpoint_id, name):
        assert (token, endpoint_id, name) == (TICKET, ENDPOINT, "Mobile")
        return {"invite": "earlink-pair:synthetic", "device_id": "phone"}


def test_device_routes_are_opt_in(fresh_env):
    enable_external(fresh_env)
    with TestClient(fresh_env.app(), base_url=PUBLIC) as web:
        assert web.get("/v1/devices", headers=auth(fresh_env.admin)).status_code == 404


def test_device_routes_bind_the_account_and_not_the_invitation(fresh_env):
    enable_external(fresh_env)
    directory = fresh_env.directory
    operator = SecretStr(fresh_env.admin)
    one = directory.create(operator, subject="one").credential.get_secret_value()
    two = directory.create(operator, subject="two").credential.get_secret_value()
    config = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    exchange = Exchange()
    app = multiuser.create_multiuser_app(config, device_exchange=exchange)
    body = {"token": TICKET, "endpoint_id": ENDPOINT, "name": "Mobile"}
    with TestClient(app, base_url=PUBLIC) as web:
        assert exchange.started and not exchange.closed
        assert web.get("/v1/devices").status_code == 401
        assert web.get("/v1/devices", headers=auth(one)).json() == {
            "devices": [{"device_id": "one-device", "name": "one"}]
        }
        csrf = {"Origin": PUBLIC}
        token = auth(two) | csrf
        assert web.delete("/v1/devices/one-device", headers=token).status_code == 404
        assert web.delete("/v1/devices/two-device", headers=auth(two)).status_code == 403
        assert web.delete("/v1/devices/two-device", headers=token).json() == {"revoked": True}
        assert web.post("/v1/devices/redeem", json=body).status_code == 403
        assert web.post("/v1/devices/redeem", headers=token, json=body).status_code == 400
        assert (
            web.post("/v1/devices/redeem", headers=csrf, json=body | {"account": "one"}).status_code
            == 422
        )
        response = web.post("/v1/devices/redeem", headers=csrf, json=body)
        assert response.json() == {"invite": "earlink-pair:synthetic", "device_id": "phone"}
        assert response.headers["Cache-Control"] == "no-store"
        assert web.get(ORIGIN + "/v1/devices", headers=auth(one)).status_code == 404
    assert exchange.closed


def test_invitation_returns_scannable_matrix(fresh_env):
    pytest.importorskip("qrcode")
    enable_external(fresh_env)
    config = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    exchange = Exchange()
    app = multiuser.create_multiuser_app(config, device_exchange=exchange)
    with TestClient(app, base_url=PUBLIC) as web:
        response = web.post(
            "/v1/devices/invitations", headers=auth(fresh_env.admin) | {"Origin": PUBLIC}
        )
        assert response.status_code == 201
        assert response.headers["Cache-Control"] == "no-store"
        result = response.json()
        assert result["link"].endswith("operator-" + TICKET)
        assert result["qr"] and len(set(map(len, result["qr"]))) == 1
        assert exchange.invited == ("operator", "phone")
        url = "/v1/devices/invitations"
        h = auth(fresh_env.admin) | {"Origin": PUBLIC}
        for payload in ({}, {"device_type": "phone"}, {"device_type": "desktop"}):
            assert web.post(url, headers=h, json=payload).status_code == 201
            assert exchange.invited == ("operator", payload.get("device_type", "phone"))
        for payload in (
            {"account": "foreign"},
            {"device_type": True},
            {"device_type": "tablet"},
            {"device_type": None},
            {"source": "desktop:forged"},
        ):
            assert web.post(url, headers=h, json=payload).status_code == 422
        assert web.post(url + "?device_type=desktop", headers=h).status_code == 422
        assert web.post(url, headers=h, content=b"{}").status_code == 422
        assert (
            web.post(
                url,
                headers=h | {"Content-Type": "application/json"},
                content=b'{"device_type":"desktop","device_type":"phone"}',
            ).status_code
            == 422
        )
        assert (
            web.post(url, headers={"Origin": PUBLIC}, json={"device_type": "desktop"}).status_code
            == 401
        )
        assert (
            web.post(
                url, headers=auth(fresh_env.admin), json={"device_type": "desktop"}
            ).status_code
            == 403
        )
        redeem = {
            "token": TICKET,
            "endpoint_id": ENDPOINT,
            "name": "phone",
            "device_type": "desktop",
        }
        assert (
            web.post("/v1/devices/redeem", headers={"Origin": PUBLIC}, json=redeem).status_code
            == 422
        )
        assert any("1" in row for row in result["qr"])


def test_device_socket_behind_explicit_rewriting_ingress(fresh_env, monkeypatch):
    from ear_api import device_config

    enable_external(fresh_env)
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    monkeypatch.setenv("EAR_API_DEVICE_SOCKET_CONFIG", "/protected/socket-config.json")
    monkeypatch.setenv("EAR_API_DEVICE_REWRITTEN_INGRESS", "1")
    monkeypatch.setattr(device_config, "configured_socket_exchange", lambda _: Exchange())
    body = {"token": TICKET, "endpoint_id": ENDPOINT, "name": "Mobile"}
    with TestClient(multiuser.create_multiuser_app(settings), base_url=ORIGIN) as web:
        assert web.get("/v1/devices").status_code == 401
        assert web.post("/v1/devices/redeem", json=body).status_code == 403
        assert (
            web.post("/v1/devices/redeem", headers={"Origin": PUBLIC}, json=body).status_code == 403
        )
        assert (
            web.post("/v1/devices/redeem", headers={"Origin": ORIGIN}, json=body).status_code == 200
        )


def test_device_configuration_starts_real_endpoint(fresh_env, tmp_path, monkeypatch):
    pytest.importorskip("iroh")
    pytest.importorskip("qrcode")
    enable_external(fresh_env)
    config_path = tmp_path / "device-config.json"
    config_path.write_text(
        json.dumps(
            {
                "bind": "127.0.0.1:0",
                "state_dir": str(private(tmp_path / "device-state")),
                "accounts": {
                    "operator": {
                        "root": str(private(tmp_path / "mailbox")),
                        "audio_target": "speech",
                    }
                },
            }
        )
    )
    config_path.chmod(0o600)
    monkeypatch.setenv("EAR_API_DEVICE_EXCHANGE_CONFIG", str(config_path))
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    with TestClient(multiuser.create_multiuser_app(settings), base_url=PUBLIC) as web:
        headers = auth(fresh_env.admin) | {"Origin": PUBLIC}
        # The bootstrap account has no ready runtime: even with a configured inbox,
        # the real admission hook never grants it an actual device invitation yet.
        issued = web.post("/v1/devices/invitations", headers=headers)
        assert issued.status_code == 403
        assert issued.json()["code"] == "forbidden"
        assert web.get("/v1/devices", headers=headers).json() == {"devices": []}
        # Real managed HTTP -> EarLink listener. Saving a relay must not connect
        # to the draft target, change the running relay or expose its token.
        path = "/v1/admin/device-exchange/settings"
        before = web.get(path, headers=headers).json()
        assert before["relay"]["url"] is None and before["origin"] == PUBLIC
        draft = {
            "url": "https://relay.example.test",
            "quic_port": None,
            "token_action": "replace",
            "token": "synthetic-replacement",
        }
        saved = web.put(
            path,
            headers=headers,
            json={"revision": before["revision"], "allow_new_pairing": False, "relay": draft},
        )
        assert saved.status_code == 200 and draft["token"] not in saved.text
        assert saved.json()["restart_required"] and saved.json()["relay"]["token_configured"]
        check = web.post("/v1/admin/device-exchange/check", headers=headers, json={}).json()
        assert (check["service"], check["relay"], check["public_origin"]) == (
            "running",
            "disabled",
            PUBLIC,
        )


def test_raw_materials_personal_lane_and_application_gates(fresh_env, terminals):
    enable_external(fresh_env)
    calls = []

    class Receipts(Exchange):
        async def list_materials(self, account, before):
            calls.append((account, before))
            if before == 2:
                raise RuntimeError("private worker detail")
            return {"items": [], "next_before": None}

    users = [fresh_env.enroll(key, ready=True) for key in (C, D)]
    for key in (C, D):
        fresh_env.publish(key, fresh_env.descriptor(key))
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    app = multiuser.create_multiuser_app(settings, device_exchange=Receipts())
    route = "/v1/raw-materials"
    controls = "/v1/settings/module-controls/raw_materials"
    with TestClient(app, base_url=PUBLIC) as web:
        assert web.get(route).status_code == 401
        assert web.get(route, headers=auth(fresh_env.admin)).status_code == 503
        for user in users:
            h = auth(user)
            assert web.get(route, headers=h).status_code == 404
            assert (
                web.put(
                    controls,
                    headers=h | {"Origin": PUBLIC},
                    json={"enabled": True, "expected_revision": 1},
                ).status_code
                == 200
            )
            views = web.get("/v1/web-views", headers=h).json()["modules"]
            assert [v["id"] for v in views] == ["raw_materials"]
            for asset in views[0]["frontend"]["assets"]:
                assert web.get("/results/module-assets/raw_materials/" + asset).status_code == 200
            for query in (
                "account=other",
                "before=0",
                "before=-1",
                "before=2&before=1",
                "before=9007199254740992",
            ):
                assert web.get(route + "?" + query, headers=h).status_code == 422
            assert web.get(ORIGIN + route, headers=h).status_code == 404
            reply = web.get(route, headers=h)
            assert reply.json() == {"items": [], "next_before": None}
            assert "no-store" in reply.headers["cache-control"]
            assert web.get(route + "?before=3", headers=h).status_code == 200
        assert calls == [(C, None), (C, 3), (D, None), (D, 3)]
        failed = web.get(route + "?before=2", headers=auth(users[1]))
        assert failed.status_code == 503 and "private" not in failed.text
        assert (
            web.put(
                "/v1/settings/system/module-controls/raw_materials",
                headers=auth(fresh_env.admin) | {"Origin": PUBLIC},
                json={"enabled": False, "expected_revision": 1},
            ).status_code
            == 200
        )
        for user in users:
            assert web.get(route, headers=auth(user)).status_code == 404
            assert web.get("/v1/web-views", headers=auth(user)).json()["modules"] == []
        assert len(calls) == 5


def test_receipt_reader_without_device_exchange_or_model(fresh_env, terminals):
    users = [fresh_env.enroll(key, ready=True) for key in (C, D)]
    for key in (C, D):
        fresh_env.publish(key, fresh_env.descriptor(key))
    calls = []

    async def history(subject, before):
        calls.append((subject, before))
        return {"items": [{"receipt_id": f"synthetic-{subject}"}], "next_before": None}

    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    app = multiuser.create_multiuser_app(settings, receipt_reader=history)
    with TestClient(app, base_url=ORIGIN) as web:
        route = "/v1/apps/raw_materials/raw-materials"
        for user, subject in zip(users, (C, D), strict=True):
            h = auth(user)
            assert web.get(route, headers=h).status_code == 404
            assert (
                web.put(
                    "/v1/settings/module-controls/raw_materials",
                    headers=h | {"Origin": ORIGIN},
                    json={"enabled": True, "expected_revision": 1},
                ).status_code
                == 200
            )
            assert web.get(route + "?account=other", headers=h).status_code == 422
            assert web.get(route + "?before=5", headers=h).json()["items"] == [
                {"receipt_id": f"synthetic-{subject}"}
            ]
        assert calls == [(C, 5), (D, 5)]
