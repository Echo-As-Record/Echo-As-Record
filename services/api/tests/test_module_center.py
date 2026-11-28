from __future__ import annotations

import threading
from dataclasses import dataclass

import pytest
from ear_api.app import create_app
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tools.ear_module_broker import Observation, serve

from .conftest import settings

ORIGIN = "http://127.0.0.1:18186"
API = "/v1/module-center"


@dataclass
class _Host:
    running: bool = True
    operations: int = 0

    def observe(self) -> Observation:
        return Observation("running" if self.running else "stopped")

    def request(self, enabled: bool) -> bool:
        self.operations += 1
        self.running = enabled
        return True


@pytest.fixture
def broker(tmp_path):
    stop = threading.Event()
    path = tmp_path / "control"
    tmp_path.chmod(0o700)
    host = _Host()
    thread = threading.Thread(target=serve, args=(path, host, stop.is_set), daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if (path / "module-center.sock").exists():
                break
            stop.wait(0.02)
        else:
            pytest.fail("broker did not start")
        yield path, host
    finally:
        stop.set()
        thread.join(3)
        assert not thread.is_alive()


def _settings(**kwargs):
    return settings("http://127.0.0.1:9", public_origin=ORIGIN, **kwargs)


def test_defaults_leave_routes_unchanged_and_require_explicit_loopback_admin(tmp_path):
    for kwargs in (
        {},
        {"test_no_auth": True},
        {"test_no_auth": True, "test_no_auth_role": "admin", "static_dir": None},
    ):
        with pytest.raises(ValidationError, match="module center requires"):
            _settings(module_center_directory=tmp_path, **kwargs)
    with TestClient(create_app(_settings()), base_url=ORIGIN) as client:
        assert client.get("/modules/").status_code == 404
        assert client.get(API).status_code == 404
        assert "module_center" not in client.get("/v1/session").json()
        assert client.get("/results/").status_code == 200


def test_independent_no_bearer_toggles_and_boundary(broker):
    path, host = broker
    configured = _settings(
        test_no_auth=True, test_no_auth_role="admin", module_center_directory=path
    )
    with TestClient(create_app(configured), base_url=ORIGIN) as client:
        assert client.get("/v1/session").json()["module_center"] is True
        assert client.get("/modules/").status_code == 200
        assert client.get("/modules/module-center.js").status_code == 200
        assert client.get("/workspace/").status_code == 200
        assert client.get("/plugins/").status_code == 200
        assert client.get("/plugins/results.html").status_code == 404
        assert client.get("/results/").status_code == 200
        before = {v["id"]: v for v in client.get(API).json()["modules"]}
        assert all(x["enabled"] and x["revision"] == 1 for x in before.values())
        new = {"enabled": False, "expected_revision": 1}
        url = API + "/results"
        for hdr in (
            {},
            {"Origin": "http://localhost:18186"},
            {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
            {"Origin": ORIGIN, "Host": "localhost:18186"},
        ):
            assert client.put(url, headers=hdr, json=new).status_code == 403
        ok = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
        assert client.put(API + "/anything", headers=ok, json=new).status_code == 422
        assert client.put(url, headers=ok, json=new | {"unit": "other.service"}).status_code == 422
        assert client.put(url, headers=ok, json=new | {"enabled": 0}).status_code == 422
        assert client.put(url, headers=ok, json=new | {"expected_revision": 9}).status_code == 409
        assert client.put(url, headers=ok, json=new).json()["state"] == "stopped"
        assert client.get("/", follow_redirects=False).headers["location"] == "/results/"
        assert "活动与笔记已停用" in client.get("/results/?view=timeline").text
        assert "活动与笔记已停用" in client.get("/results/results.html").text
        assert client.get("/results/results.js").status_code == 404
        assert client.get("/plugins/results.html").status_code == 404
        assert client.get("/workspace/").status_code == 200
        assert host.running and host.operations == 0
        assert (
            client.put(url, headers=ok, json={"enabled": True, "expected_revision": 2}).status_code
            == 200
        )
        assert 'id="board"' in client.get("/results/").text
        change = client.put(API + "/librechat", headers=ok, json=new)
        assert change.status_code == 200 and change.json()["pending"]
        assert client.get("/results/").status_code == 200
        modules = {}
        for _ in range(50):
            modules = {v["id"]: v for v in client.get(API).json()["modules"]}
            if not modules["librechat"]["pending"]:
                break
            threading.Event().wait(0.05)
        assert modules["librechat"]["state"] == "stopped" and host.operations == 1
        assert modules["results"]["enabled"] and modules["results"]["revision"] == 3
