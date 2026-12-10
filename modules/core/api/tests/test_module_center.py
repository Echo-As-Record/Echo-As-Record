from __future__ import annotations

import threading
from dataclasses import dataclass

import pytest
from ear_api.app import create_app
from ear_api.module_center import ModuleCenter, ModuleControl
from ear_api.module_manifests import InstalledModule, ModuleManifest, discover_installed_modules
from ear_api.upstream import GatewayError, Upstream
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tools.ear_module_broker import Observation, serve

from .conftest import settings

ORIGIN = "http://127.0.0.1:18186"
API = "/v1/module-center"
WEB_VIEWS = "/v1/web-views"
READING_APPS = {"activity_notes", "sequential_records"}
BASE_MODULES = {"legacy_ear", "collect_librechat", "librechat"} | READING_APPS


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
        assert client.get("/v1/settings/navigation").json() == {"groups": []}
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
        assert previous.headers["location"] == "/results/?view=settings&item=preprocessing-modules"
        page = client.get("/modules/").text
        assert 'data-setting-id="preprocessing-modules"' in page
        assert 'data-setting-id="application-modules"' in page
        assert 'data-setting-id="module-center"' not in page
        assert client.get("/modules/module-center.js").status_code == 404
        assert client.get("/workspace/").status_code == 200
        assert client.get("/plugins/").status_code == 200
        assert client.get("/plugins/results.html").status_code == 404
        assert client.get("/results/").status_code == 200
        before = {v["id"]: v for v in client.get(API).json()["modules"]}
        assert set(before) == BASE_MODULES
        assert before["legacy_ear"]["category"] == "collection"
        assert before["legacy_ear"]["frontend"] is None
        collect = before["collect_librechat"]
        assert collect["category"] == "collection" and not collect["manageable"]
        assert collect["frontend"] is None and collect["enabled"] is None
        assert before["librechat"]["category"] == "preprocessing"
        assert before["legacy_ear"]["state"] == "manual"
        assert before["legacy_ear"]["name"] == "旧 Ear 导入"
        assert before["librechat"]["frontend"] is None
        for app_id in READING_APPS:
            app = before[app_id]
            assert app["category"] == "application" and not app["manageable"]
            assert app["enabled"] is None and app["revision"] is None
            assert app["frontend"]["view_id"] == app_id.replace("_", "-")
        assert all("config" not in m and "settings" not in m for m in before.values())
        assert client.get("/v1/settings/modules").status_code == 404
        for module_id in ("legacy_ear", "librechat"):
            row = before[module_id]
            assert row["manageable"] and row["enabled"] and row["revision"] == 1
        new = {"enabled": False, "expected_revision": 1}
        url = API + "/legacy_ear"
        for hdr in (
            {},
            {"Origin": "http://localhost:18186"},
            {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
            {"Origin": ORIGIN, "Host": "localhost:18186"},
        ):
            assert client.put(url, headers=hdr, json=new).status_code == 403
        ok = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
        for retired in ("results", *READING_APPS, "collect_librechat", "anything"):
            assert client.put(f"{API}/{retired}", headers=ok, json=new).status_code == 422
        assert client.put(url, headers=ok, json=new | {"unit": "other.service"}).status_code == 422
        assert client.put(url, headers=ok, json=new | {"enabled": 0}).status_code == 422
        assert client.put(url, headers=ok, json=new | {"expected_revision": 9}).status_code == 409
        assert client.put(API + "/recording_upload", headers=ok, json=new).status_code == 404
        assert (
            client.put(
                API + "/location_upload", headers=ok, json={**new, "enabled": True}
            ).status_code
            == 404
        )
        assert client.put(url, headers=ok, json=new).json() == {
            "id": "legacy_ear",
            "category": "collection",
            "state": "stopped",
            "revision": 2,
            "enabled": False,
            "pending": False,
        }
        assert client.get("/", follow_redirects=False).headers["location"] == "/results/"
        assert client.get("/results/").status_code == 200
        assert client.get("/results/results.js").status_code == 200
        assert client.get("/workspace/").status_code == 200
        assert host.running and host.operations == 0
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
        assert modules["legacy_ear"]["enabled"] is False
        assert all(modules[app_id] == before[app_id] for app_id in READING_APPS)


def test_recording_admission_separate_from_existing_receipts_and_modules(broker, tmp_path):
    from ear_adapter.recording_intake import RecordingIntake

    from .test_recording_upload import TIME, gateway, wav

    path, host = broker
    app, wire = gateway(
        tmp_path / "spool",
        public_origin=ORIGIN,
        test_no_auth=True,
        test_no_auth_role="admin",
        module_center_directory=path,
    )
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    same = {"Origin": ORIGIN}
    upload = same | {"X-Recording-Started-At": TIME, "Content-Type": "audio/wav"}
    with (
        TestClient(app, base_url=ORIGIN) as client,
        intake.worker() as worker,
        worker.advertise_ready(),
    ):
        assert client.get("/v1/session").json()["recording_upload"] is True
        assert client.get("/recording-upload/").status_code == 200
        before = client.post("/v1/recording-uploads", headers=upload, content=wav())
        assert before.status_code == 202
        receipt = before.json()["id"]
        assert client.get("/v1/recording-uploads").json()["processing"] is True
        calls = wire.calls
        modes = {m["id"]: m for m in client.get(API).json()["modules"]}
        assert set(modes) == BASE_MODULES | {"recording_upload"}
        views = client.get(WEB_VIEWS).json()
        assert {m["id"] for m in views["modules"]} == READING_APPS | {"recording_upload"}
        assert modes["recording_upload"]["name"] == "录音预处理"
        assert modes["recording_upload"]["frontend"]["path"] == "/recording-upload/"
        assert modes["recording_upload"]["frontend"]["view_id"] == "recording"
        assert "recording-view.js" in modes["recording_upload"]["frontend"]["assets"]
        assert (
            client.put(
                API + "/recording_upload",
                headers=same,
                json={"enabled": False, "expected_revision": 1},
            ).status_code
            == 200
        )
        # The in-flight lease need not clear before policy gates it.
        assert intake.processing_ready()
        assert "recording_upload" not in client.get("/v1/session").json()
        assert client.get(WEB_VIEWS).json() == views  # admission does not affect presentation
        assert "近期录音" in client.get("/recording-upload/").text
        assert client.get("/recording-upload/recording-upload.js").status_code == 200
        assert client.get("/recording-upload/recording.js").status_code == 200
        assert client.get("/recording-upload/module-ui.js").status_code == 200
        blocked = client.post("/v1/recording-uploads", headers=upload, content=b"unread")
        assert blocked.status_code == 503 and blocked.json()["code"] == "recording_upload_disabled"
        assert wire.calls == calls  # no Storage auth/ingest session, staging or second receipt
        receipt_status = client.get(f"/v1/recording-uploads/{receipt}")
        assert receipt_status.status_code == 200
        assert client.get("/v1/recording-uploads").json() == {
            "items": [receipt_status.json()],
            "enabled": False,
            "processing": False,
        }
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


def test_settings_navigation_lists_three_management_items_with_the_center(broker):
    path, host = broker
    base = dict(test_no_auth=True, test_no_auth_role="admin", module_center_directory=path)
    route = "/v1/settings/navigation"
    management = [
        {"id": "collection-modules", "label": "采集渠道管理"},
        {"id": "preprocessing-modules", "label": "预处理模块管理"},
        {"id": "application-modules", "label": "应用管理"},
    ]
    core = {"id": "core", "label": "核心"}
    with TestClient(create_app(_settings(**base)), base_url=ORIGIN) as client:
        assert client.get(route).json() == {"groups": [core | {"items": management}]}
        assert client.get("/settings/").status_code == 200
    config = _settings(
        **base, model_settings_file=path / "example.json", test_no_auth_model_settings=True
    )
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        assert client.get(route).json() == {
            "groups": [
                core | {"items": [{"id": "model-gateway", "label": "大模型调用"}, *management]}
            ]
        }
        assert client.get("/results/results-settings.js").status_code == 200
        assert client.get("/modules/", follow_redirects=False).headers["location"] == (
            "/results/?view=settings&item=preprocessing-modules"
        )
        for item in ("collection-modules", "preprocessing-modules", "application-modules"):
            redirect = client.get(f"/settings/?item={item}", follow_redirects=False)
            assert redirect.status_code == 307
            assert redirect.headers["location"] == f"/results/?view=settings&item={item}"
        old = client.get(
            "/settings/?item=module-center&return=view%3Dtimeline", follow_redirects=False
        )
        assert old.headers["location"] == "/results/?view=settings"
        assert client.get("/modules/module-center.js").status_code == 404
        assert client.get("/model-settings/").status_code == 200
        assert host.operations == 0


def test_installed_manifest_without_controller_is_display_only(broker, monkeypatch, tmp_path):
    path, host = broker
    manifest = ModuleManifest.model_validate(
        {
            "metadata": {
                "id": "summary_reports_v2",
                "name": "汇总报表",
                "description": "查看已有产物的汇总。",
                "category": "application",
                "version": "1.2",
            },
            "frontend": {"label": "查看汇总", "path": "/report-summary/"},
        }
    )
    catalog = {
        **discover_installed_modules(),
        manifest.metadata.id: InstalledModule(manifest, tmp_path),
    }
    monkeypatch.setattr("ear_api.app.discover_installed_modules", lambda **_kwargs: catalog)
    config = _settings(test_no_auth=True, test_no_auth_role="admin", module_center_directory=path)
    with TestClient(create_app(config), base_url=ORIGIN) as client:
        modules = {item["id"]: item for item in client.get(API).json()["modules"]}
        assert modules[manifest.metadata.id] == {
            "id": manifest.metadata.id,
            "name": "汇总报表",
            "description": "查看已有产物的汇总。",
            "category": "application",
            "version": "1.2",
            "enabled": None,
            "revision": None,
            "state": "unknown",
            "pending": False,
            "manageable": False,
            "frontend": {"label": "查看汇总", "path": "/report-summary/"},
        }
        assert client.get("/report-summary/").status_code == 404
        change = client.put(
            f"{API}/{manifest.metadata.id}",
            headers={"Origin": ORIGIN},
            json={"enabled": True, "expected_revision": 1},
        )
        assert change.status_code == 422
        assert host.operations == 0


def test_location_policy_is_explicit_and_preserves_owner_receipts(broker):
    from .test_location_upload import BODY, CONFIG, GPS_ID, PATH, make_wire

    path, host = broker
    cfg = _settings(
        **CONFIG, test_no_auth=True, test_no_auth_role="admin", module_center_directory=path
    )
    calls = []
    app = create_app(cfg, upstream=Upstream(cfg, make_wire(calls)))
    origin = {"Origin": ORIGIN}
    confirm = origin | {"X-Location-Upload-Confirm": "true"}
    with TestClient(app, base_url=ORIGIN) as client:
        before = {item["id"]: item for item in client.get(API).json()["modules"]}
        assert before["location_upload"]["frontend"]["view_id"] == "location"
        assert before["location_upload"]["state"] == "stopped"
        assert before["location_upload"]["enabled"] is False
        assert "location_upload" not in client.get("/v1/session").json()
        views = client.get(WEB_VIEWS).json()
        assert {m["id"] for m in views["modules"]} == READING_APPS | {"location_upload"}
        assert client.post(PATH + "/preview", headers=origin, json=BODY).status_code == 503
        assert client.post(PATH, headers=confirm, json=BODY).status_code == 503
        assert calls == []
        desired = {"enabled": True, "expected_revision": 1}
        url = API + "/location_upload"
        assert client.put(url, json=desired).status_code == 403
        enabled = client.put(url, headers=origin, json=desired)
        assert enabled.status_code == 200
        assert enabled.json()["state"] == "unknown"  # admission, not a running process
        assert enabled.json()["revision"] == 2
        assert client.put(url, headers=origin, json=desired).status_code == 409
        assert client.get("/v1/session").json()["location_upload"] is True
        assert client.get(WEB_VIEWS).json() == views
        # Persisted enablement is not configuration and cannot expose a start control.
        unconfigured = _settings(
            test_no_auth=True, test_no_auth_role="admin", module_center_directory=path
        )
        with TestClient(create_app(unconfigured), base_url=ORIGIN) as other:
            assert "location_upload" not in {m["id"] for m in other.get(API).json()["modules"]}
            assert other.put(url, headers=origin, json=desired).status_code == 404
            assert other.post(PATH, headers=confirm, json=BODY).status_code == 503
        assert client.post(PATH + "/preview", headers=origin, json=BODY).status_code == 200
        assert client.post(PATH, headers=origin, json=BODY).status_code == 422
        assert client.post(PATH, headers=confirm, json=BODY).status_code == 202
        assert (
            client.put(
                url, headers=origin, json={"enabled": False, "expected_revision": 2}
            ).status_code
            == 200
        )
        assert client.get(PATH).json()["enabled"] is False
        assert client.get(PATH + "/" + GPS_ID).status_code == 200
        assert client.post(PATH, headers=confirm, json=BODY).status_code == 503
        after = {item["id"]: item for item in client.get(API).json()["modules"]}
        before.pop("location_upload")
        after.pop("location_upload")
        assert after == before
        assert host.operations == 0
        assert sum(method == "POST" for method, _ in calls) == 1


def test_new_center_accepts_old_socket_list_without_projecting_retired_results(broker, monkeypatch):
    path, _ = broker
    real_request = ModuleCenter._request

    def legacy_request(self, payload):
        reply = real_request(self, payload)
        retired = {
            "id": "results",
            "category": "application",
            "enabled": False,
            "revision": 9,
            "pending": False,
            "state": "stopped",
        }
        return {
            "modules": [retired, *(m for m in reply["modules"] if m["id"] != "location_upload")]
        }

    monkeypatch.setattr(ModuleCenter, "_request", legacy_request)
    result = ModuleCenter(path).list_modules(recording_configured=True, location_configured=True)
    rows = {m["id"]: m for m in result["modules"]}
    assert set(rows) == BASE_MODULES | {"recording_upload", "raw_materials"}
    assert rows["legacy_ear"]["category"] == "collection"
    assert rows["legacy_ear"]["manageable"] is True


@pytest.mark.parametrize("broker_category", ["preprocessing", "collection"])
def test_legacy_reclassification_preserves_broker_protocol(monkeypatch, tmp_path, broker_category):
    calls = []

    def request(self, payload):
        calls.append(payload)
        status = {
            "id": "legacy_ear",
            "category": broker_category,
            "enabled": True,
            "revision": 7,
            "pending": False,
            "state": "manual",
        }
        if payload == {"op": "list"}:
            return {"modules": [status]}
        return status | {"enabled": False, "state": "stopped", "revision": 8}

    monkeypatch.setattr(ModuleCenter, "_request", request)
    center = ModuleCenter(tmp_path)
    rows = {m["id"]: m for m in center.list_modules(recording_configured=False)["modules"]}
    assert rows["legacy_ear"]["category"] == "collection"
    assert rows["legacy_ear"]["state"] == "manual" and rows["legacy_ear"]["manageable"]
    assert not rows["collect_librechat"]["manageable"]
    changed = center.set("legacy_ear", ModuleControl(enabled=False, expected_revision=7))
    assert changed == {
        "id": "legacy_ear",
        "category": "collection",
        "enabled": False,
        "revision": 8,
        "pending": False,
        "state": "stopped",
    }
    assert calls == [
        {"op": "list"},
        {"op": "set", "id": "legacy_ear", "enabled": False, "expected_revision": 7},
    ]


@pytest.mark.parametrize(
    ("module_id", "category"), [("librechat", "collection"), ("legacy_ear", "application")]
)
def test_only_legacy_accepts_a_changed_broker_category(monkeypatch, tmp_path, module_id, category):
    row = {
        "id": module_id,
        "category": category,
        "enabled": False,
        "revision": 8,
        "pending": False,
        "state": "stopped",
    }

    def request(self, payload):
        return {"modules": [row]} if payload["op"] == "list" else row

    monkeypatch.setattr(ModuleCenter, "_request", request)
    center = ModuleCenter(tmp_path)
    with pytest.raises(GatewayError) as listing:
        center.list_modules(recording_configured=False)
    assert listing.value.status == 503
    with pytest.raises(GatewayError) as update:
        center.set(module_id, ModuleControl(enabled=False, expected_revision=7))
    assert update.value.status == 503
