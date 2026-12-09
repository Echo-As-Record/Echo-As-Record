"""The API may persist module intent while the worker and its SDK are absent."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from ear_api import device_module, device_never
from ear_api.device_purge import request_from_api
from ear_api.device_socket import SocketExchangeError
from ear_api.upstream import GatewayError
from fastapi.testclient import TestClient
from pydantic import SecretStr

from .test_external_https_origin import PUBLIC, enable_external
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import auth


def test_module_works_without_worker_and_never_forwards_commands(fresh_env, tmp_path, monkeypatch):
    enable_external(fresh_env)
    directory = tmp_path / "module"
    directory.mkdir(mode=0o700)
    config = tmp_path / "socket.json"
    config.write_text(
        json.dumps({"socket_path": str(tmp_path / "absent.sock"), "bearer": "s" * 43})
    )
    config.chmod(0o600)
    monkeypatch.setenv("EAR_API_DEVICE_SOCKET_CONFIG", str(config))
    monkeypatch.setenv("EAR_API_DEVICE_MODULE_DIR", str(directory))
    user = fresh_env.directory.create(SecretStr(fresh_env.admin), subject="guest").credential
    path = device_module.PATH
    with TestClient(fresh_env.app(), base_url=PUBLIC) as web:
        headers = auth(fresh_env.admin) | {"Origin": PUBLIC}
        command = {"revision": 0, "action": "enable"}
        assert web.get(path).status_code == 401
        assert (
            web.put(
                path, json=command, headers=auth(user.get_secret_value()) | {"Origin": PUBLIC}
            ).status_code
            == 403
        )
        assert web.put(path, json=command, headers=auth(fresh_env.admin)).status_code == 403
        assert (
            web.put(
                path, json=command, headers=headers | {"Origin": "https://other.invalid"}
            ).status_code
            == 403
        )
        assert web.put(path, json=command | {"unit": "unknown"}, headers=headers).status_code == 422
        assert (
            web.put(path, json={"revision": 0, "action": "restart"}, headers=headers).status_code
            == 409
        )
        assert list(directory.iterdir()) == []
        assert web.get(path, headers=headers).json() == {
            "revision": 0,
            "enabled": False,
            "observed": None,
        }
        saved = web.put(path, json=command, headers=headers)
        assert saved.json() == {"revision": 1, "enabled": True, "observed": None}
        assert saved.headers["cache-control"] == "no-store"
        assert web.put(path, json=command, headers=headers).status_code == 409
        assert web.get("/v1/admin/device-exchange/settings", headers=headers).status_code == 503
        assert [p.name for p in directory.iterdir()] == ["desired.json"]
        # Only a host that has completed the transition may publish observed.json.
        ack = directory / "observed.json"
        ack.write_bytes((directory / "desired.json").read_bytes())
        ack.chmod(0o600)
        assert web.get(path, headers=headers).json()["observed"] == {"revision": 1, "enabled": True}
        assert web.put(path, json={"revision": 1, "action": "restart"}, headers=headers).json() == {
            "revision": 2,
            "enabled": True,
            "observed": {"revision": 1, "enabled": True},
        }
        disabled = web.put(path, json={"revision": 2, "action": "disable"}, headers=headers).json()
        assert not disabled["enabled"] and disabled["observed"]["enabled"]
        # A trusted host must not treat this stopped/unreachable worker as never-stored.
        for action in ("capture", "absent", "remove"):
            with pytest.raises(SocketExchangeError, match=r"^unavailable$"):
                request_from_api(
                    "guest", "guest", 1, action, None if action == "capture" else "a" * 64
                )


@pytest.mark.parametrize("source", ["profile", "genesis-marker", "legacy-purge"])
def test_module_refuses_purge_generations(fresh_env, tmp_path, monkeypatch, source):
    enable_external(fresh_env)
    monkeypatch.setenv("EAR_API_DEVICE_MODULE_DIR", str(tmp_path / "module"))
    monkeypatch.setenv("EAR_API_DEVICE_SOCKET_CONFIG", str(tmp_path / "socket.json"))
    if source == "profile":
        monkeypatch.setenv(device_never.ENV, device_never.PROFILE)
    elif source == "genesis-marker":
        (fresh_env.directory._file.path.parent / device_never.TWIN).touch()
    else:
        monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    with pytest.raises(
        ValueError, match=r"not available in this generation|does not support account purge"
    ):
        fresh_env.app()


def test_invalid_metadata_fails_closed_and_parallel_changes_have_one_winner(tmp_path):
    module = device_module.DeviceModule(str(tmp_path))

    def enable(_):
        try:
            module.apply({"revision": 0, "action": "enable"})
            return 200
        except GatewayError as exc:
            return exc.status

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(enable, range(4))) == [200, 409, 409, 409]
    ack = tmp_path / "observed.json"
    ack.symlink_to(tmp_path / "desired.json")
    with pytest.raises(GatewayError) as unsafe:
        module.apply(None)
    assert unsafe.value.status == 503
    ack.unlink()
    ack.write_text('{"revision":9,"enabled":true}')
    ack.chmod(0o600)
    with pytest.raises(GatewayError) as invalid:
        module.apply({"revision": 1, "action": "disable"})
    assert invalid.value.status == 503
    assert json.loads((tmp_path / "desired.json").read_bytes()) == {"revision": 1, "enabled": True}
