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
        previous = client.get("/modules/", follow_redirects=False)
        assert previous.status_code == 307
        assert previous.headers["location"] == "/results/?view=settings&item=module-center"
        assert 'data-setting-id="module-center"' in client.get("/modules/").text
        assert client.get("/modules/module-center.js").status_code == 200
        assert client.get("/workspace/").status_code == 200
        assert client.get("/plugins/").status_code == 200
        assert client.get("/plugins/results.html").status_code == 404
        assert client.get("/results/").status_code == 200
        before = {v["id"]: v for v in client.get(API).json()["modules"]}
        assert set(before) == {"results", "librechat", "legacy_ear"}
        assert before["legacy_ear"]["state"] == "manual"
        assert before["legacy_ear"]["name"] == "旧 Ear 导入"
        assert before["librechat"]["frontend"] is None
        assert before["results"]["frontend"]["path"] == "/results/"
        assert all("config" not in m and "settings" not in m for m in before.values())
        assert client.get("/v1/settings/modules").status_code == 404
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
        assert client.put(API + "/recording_upload", headers=ok, json=new).status_code == 404
        assert client.put(API + "/legacy_ear", headers=ok, json=new).json()["state"] == "stopped"
        assert client.put(url, headers=ok, json=new).json()["state"] == "stopped"
        assert client.get("/", follow_redirects=False).headers["location"] == "/results/"
        assert "结果浏览已停用" in client.get("/results/?view=timeline").text
        assert "结果浏览已停用" in client.get("/results/results.html").text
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


def test_recording_admission_separate_from_existing_receipts_and_modules(broker, tmp_path):
    from .test_recording_upload import TIME, gateway, wav

    path, host = broker
    app, wire = gateway(
        tmp_path / "spool",
        public_origin=ORIGIN,
        test_no_auth=True,
        test_no_auth_role="admin",
        module_center_directory=path,
    )
    same = {"Origin": ORIGIN}
    upload = same | {"X-Recording-Started-At": TIME, "Content-Type": "audio/wav"}
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/v1/session").json()["recording_upload"] is True
        assert client.get("/recording-upload/").status_code == 200
        before = client.post("/v1/recording-uploads", headers=upload, content=wav())
        assert before.status_code == 202
        receipt = before.json()["id"]
        calls = wire.calls
        modes = {m["id"]: m for m in client.get(API).json()["modules"]}
        assert set(modes) == {"librechat", "results", "legacy_ear", "recording_upload"}
        assert modes["recording_upload"]["frontend"]["path"] == "/recording-upload/"
        assert (
            client.put(
                API + "/recording_upload",
                headers=same,
                json={"enabled": False, "expected_revision": 1},
            ).status_code
            == 200
        )
        assert "recording_upload" not in client.get("/v1/session").json()
        assert "模块已停用" in client.get("/recording-upload/").text
        assert client.get("/recording-upload/recording-upload.js").status_code == 404
        blocked = client.post("/v1/recording-uploads", headers=upload, content=b"unread")
        assert blocked.status_code == 503 and blocked.json()["code"] == "recording_upload_disabled"
        assert wire.calls == calls  # no Storage auth/ingest session, staging or second receipt
        assert client.get(f"/v1/recording-uploads/{receipt}").status_code == 200
        assert client.get("/workspace/").status_code == client.get("/results/").status_code == 200
        assert {
            m["id"]: m for m in client.get(API).json()["modules"] if m["id"] != "recording_upload"
        } == {k: v for k, v in modes.items() if k != "recording_upload"}
        assert (
            client.put(
                API + "/recording_upload",
                headers=same,
                json={"enabled": True, "expected_revision": 2},
            ).status_code
            == 200
        )
        again = client.post("/v1/recording-uploads", headers=upload, content=wav())
        assert again.status_code == 200 and again.json()["id"] == receipt
        assert host.operations == 0


def test_settings_navigation_only_lists_wired_handlers_and_survives_results_disable(broker):
    path, host = broker
    base = dict(test_no_auth=True, test_no_auth_role="admin", module_center_directory=path)
    route = "/v1/settings/navigation"
    management = {
        "id": "management",
        "label": "管理",
        "items": [{"id": "module-center", "label": "模块中心"}],
    }
    with TestClient(create_app(_settings(**base)), base_url=ORIGIN) as client:
        assert client.get(route).json() == {"groups": [management]}
        assert client.get("/settings/").status_code == 200
    config = _settings(
        **base, model_settings_file=path / "example.json", test_no_auth_model_settings=True
    )
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        assert client.get(route).json() == {
            "groups": [
                {
                    "id": "builtin",
                    "label": "内置模块",
                    "items": [{"id": "model-gateway", "label": "模型网关"}],
                },
                management,
            ]
        }
        assert 'href="/results/?view=settings"' in client.get("/results/").text
        old = client.get(
            "/settings/?return=date%3D2026-10-29%26view%3Dtimeline%26source%3Dlibrechat",
            follow_redirects=False,
        )
        assert old.status_code == 307
        assert old.headers["location"] == (
            "/results/?view=settings&date=2026-10-29&source=librechat&from=timeline"
        )
        assert client.get("/results/results-settings.js").status_code == 200
        assert client.get("/modules/", follow_redirects=False).headers["location"] == (
            "/results/?view=settings&item=module-center"
        )
        assert (
            client.get("/settings/?item=module-center", follow_redirects=False).headers["location"]
            == "/results/?view=settings&item=module-center"
        )
        assert (
            client.put(
                API + "/results",
                headers={"Origin": ORIGIN},
                json={
                    "enabled": False,
                    "expected_revision": 1,
                },
            ).status_code
            == 200
        )
        assert "结果浏览已停用" in client.get("/results/").text
        fallback = client.get("/modules/", follow_redirects=False)
        assert fallback.status_code == 200 and 'id="module-template"' in fallback.text
        assert (
            client.get("/settings/?item=module-center", follow_redirects=False).headers["location"]
            == "/modules/"
        )
        assert "模型网关" in client.get("/settings/?item=model-gateway").text
        assert client.get("/settings/settings.js").status_code == 200
        assert client.get("/settings/results.js").status_code == 404
        assert client.get("/model-settings/").status_code == 200
        assert host.operations == 0
