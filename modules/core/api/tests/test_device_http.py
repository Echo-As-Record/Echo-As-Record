"""Device pairing separates the native invitation and authenticated account realms."""

import json

import pytest
from ear_api import multiuser
from fastapi.testclient import TestClient
from pydantic import SecretStr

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

    async def list_devices(self, account):
        return [{"device_id": account + "-device", "name": account}]

    async def create_invitation(self, account):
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
    app = multiuser.create_multiuser_app(config, device_exchange=Exchange())
    with TestClient(app, base_url=PUBLIC) as web:
        response = web.post(
            "/v1/devices/invitations", headers=auth(fresh_env.admin) | {"Origin": PUBLIC}
        )
        assert response.status_code == 201
        assert response.headers["Cache-Control"] == "no-store"
        result = response.json()
        assert result["link"].endswith("operator-" + TICKET)
        assert result["qr"] and len(set(map(len, result["qr"]))) == 1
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
