"""Managed browser controls: public views only, independent of a personal lane."""

import asyncio
import json

import httpx
import pytest
from ear_api import device_admin, multiuser
from ear_api.device_socket import SocketExchange, SocketExchangeError
from fastapi.testclient import TestClient
from pydantic import SecretStr

from .test_device_http import Exchange
from .test_device_socket import run_uds
from .test_external_https_origin import PUBLIC, enable_external
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import auth

_RELAY = {"url": None, "quic_port": None, "token_configured": False}
_VIEW = {
    "revision": 0,
    "origin": PUBLIC,
    "relay": _RELAY,
    "effective_relay": _RELAY,
    "restart_required": False,
    "allow_new_pairing": True,
}
_CHECK = {
    "service": "running",
    "origin": PUBLIC,
    "relay": "disabled",
    "admission": "not_applicable",
    "end_to_end": "not_tested",
}


class AdminExchange(Exchange):
    def __init__(self):
        self.settings = _VIEW.copy()
        self.saves = 0

    async def get_admin_settings(self):
        return self.settings

    async def set_admin_settings(self, body):
        if body["revision"] != self.settings["revision"]:
            raise SocketExchangeError("conflict")
        self.saves += 1
        self.settings = {
            **self.settings,
            "revision": self.saves,
            "allow_new_pairing": body["allow_new_pairing"],
        }
        return self.settings

    async def check_admin_settings(self):
        return _CHECK


def test_managed_only_origin_roles_and_secret_free_results(fresh_env):
    enable_external(fresh_env)
    user = fresh_env.directory.create(
        SecretStr(fresh_env.admin), subject="owner"
    ).credential.get_secret_value()
    exchange = AdminExchange()
    app = multiuser.create_multiuser_app(
        multiuser.MultiuserSettings.model_validate(fresh_env.config), device_exchange=exchange
    )
    path = device_admin.SETTINGS
    change = {"revision": 0, "allow_new_pairing": False}
    admin = auth(fresh_env.admin) | {"Origin": PUBLIC}
    with TestClient(app, base_url=PUBLIC) as web:
        assert web.get(path).status_code == 401
        for method, url, body in (
            ("GET", path, None),
            ("PUT", path, change),
            ("POST", device_admin.CHECK, {}),
        ):
            assert (
                web.request(
                    method, url, headers=auth(user) | {"Origin": PUBLIC}, json=body
                ).status_code
                == 403
            )
        assert web.put(path, json=change, headers=auth(fresh_env.admin)).status_code == 403
        assert (
            web.put(
                path, json=change, headers=admin | {"Origin": "https://unrelated.example"}
            ).status_code
            == 403
        )
        assert web.get(path, headers=admin).json() == {**_VIEW, "public_origin": PUBLIC}
        assert web.put(path + "?role=admin", json=change, headers=admin).status_code == 422
        assert web.put(path, json={**change, "account": "owner"}, headers=admin).status_code == 422
        assert (
            web.post(
                device_admin.CHECK, json={"url": "https://unrelated.example"}, headers=admin
            ).status_code
            == 422
        )
        assert exchange.saves == 0
        saved = web.put(path, json=change, headers=admin)
        assert saved.status_code == 200 and saved.json()["allow_new_pairing"] is False
        assert saved.headers["cache-control"] == "no-store"
        assert web.put(path, json=change, headers=admin).status_code == 409
        assert web.post(device_admin.CHECK, json={}, headers=admin).json() == {
            **_CHECK,
            "public_origin": PUBLIC,
        }
        exchange.settings["token"] = "synthetic-hidden-value"
        error = web.get(path, headers=admin)
        assert error.status_code == 503 and "synthetic-hidden-value" not in error.text


def test_admin_role_rechecked_after_body(fresh_env):
    enable_external(fresh_env)
    root = SecretStr(fresh_env.admin)
    editor = fresh_env.directory.create(root, subject="editor", role="admin")
    exchange = AdminExchange()
    app = multiuser.create_multiuser_app(
        multiuser.MultiuserSettings.model_validate(fresh_env.config), device_exchange=exchange
    )

    async def run():
        async def body():
            yield b'{"revision":0,'
            fresh_env.directory.set_role(
                root, subject="editor", role="user", expected_revision=editor.account.revision
            )
            yield b'"allow_new_pairing":false}'

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=PUBLIC
        ) as web:
            result = await web.put(
                device_admin.SETTINGS,
                content=body(),
                headers=auth(editor.credential.get_secret_value())
                | {"Origin": PUBLIC, "Content-Type": "application/json"},
            )
            assert result.status_code == 403 and exchange.saves == 0

    asyncio.run(run())


def test_managed_api_through_private_sidecar_reports_its_actual_origin(
    fresh_env, tmp_path, monkeypatch
):
    from .test_multiuser import ORIGIN

    enable_external(fresh_env)
    path = tmp_path / "settings.sock"
    socket_config = tmp_path / "endpoint.json"
    socket_config.write_text(json.dumps({"socket_path": str(path), "bearer": "s" * 43}))
    socket_config.chmod(0o600)
    monkeypatch.setenv("EAR_API_DEVICE_SOCKET_CONFIG", str(socket_config))
    monkeypatch.setenv("EAR_API_DEVICE_REWRITTEN_INGRESS", "1")
    exchange = AdminExchange()
    exchange.settings["origin"] = "https://other.example.test"
    app = fresh_env.app()
    headers = auth(fresh_env.admin) | {"Origin": ORIGIN}

    async def run():
        async with run_uds(path, exchange):
            # Keep the two event loops independent, as in an actual deployment.
            def use_browser_api():
                with TestClient(app, base_url=ORIGIN) as web:
                    view = web.get(device_admin.SETTINGS, headers=headers).json()
                    assert (
                        view["public_origin"] == PUBLIC
                        and view["origin"] == exchange.settings["origin"]
                    )
                    saved = web.put(
                        device_admin.SETTINGS,
                        headers=headers,
                        json={"revision": view["revision"], "allow_new_pairing": False},
                    ).json()
                    assert not saved["allow_new_pairing"]
                    assert (
                        web.post(device_admin.CHECK, headers=headers, json={}).json()["service"]
                        == "running"
                    )

            await asyncio.to_thread(use_browser_api)

    asyncio.run(run())


def test_private_socket_manages_settings_without_forwarding_unknown_data(tmp_path):
    async def run():
        path = tmp_path / "admin.sock"
        exchange = AdminExchange()
        proxy = SocketExchange(path, bearer="s" * 43)
        await proxy.start()
        async with run_uds(path, exchange):
            assert await proxy.get_admin_settings() == _VIEW
            assert await proxy.check_admin_settings() == _CHECK
            assert (await proxy.set_admin_settings({"revision": 0, "allow_new_pairing": False}))[
                "revision"
            ] == 1
            with pytest.raises(SocketExchangeError, match=r"^conflict$"):
                await proxy.set_admin_settings({"revision": 0, "allow_new_pairing": True})
            exchange.settings["relay"] = {**_RELAY, "url": "https://unsafe.example/?token=secret"}
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                await proxy.get_admin_settings()
            async with httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=str(path)),
                base_url="http://ear-device-exchange.local",
            ) as client:
                assert (await client.post("/device-rpc/v1/settings", json={})).status_code == 401
        await proxy.close()

    asyncio.run(run())
