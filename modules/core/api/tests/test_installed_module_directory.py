"""Installed package discovery exercised through the API and Web shell router."""

import json
from pathlib import Path

import pytest
from ear_api.app import create_app
from ear_api.module_center import ModuleCenter
from fastapi.testclient import TestClient

from .conftest import settings

ORIGIN = "http://127.0.0.1:18186"
DIRECTORY = "/v1/module-center"
WEB_VIEWS = "/v1/web-views"
ASSETS = "/results/module-assets"


def _status(module_id, category):
    return {
        "id": module_id,
        "category": category,
        "enabled": True,
        "revision": 7,
        "pending": False,
        "state": "running",
    }


def _install(root: Path, module_id: str, category: str, *, frontend=None, config=None) -> Path:
    package = root / "installed_modules" / module_id
    package.mkdir(parents=True)
    manifest = {
        "metadata": {
            "id": module_id,
            "category": category,
            "name": module_id,
            "description": "Installed presentation",
        },
        "frontend": frontend,
        "config": config or {},
    }
    (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return package


def _configure(tmp_path, monkeypatch):
    root = tmp_path / "ear_api"
    root.mkdir()
    monkeypatch.setattr("ear_api.module_manifests._PACKAGE_DIR", root)
    state = tmp_path / "module-center-state.json"
    state.write_text(json.dumps({"version": 3, "results_enabled": False, "results_revision": 7}))
    cfg = settings(
        "http://127.0.0.1:9",
        public_origin=ORIGIN,
        module_center_directory=tmp_path,
        test_no_auth=True,
        test_no_auth_role="admin",
    )
    calls = []
    statuses = [_status("results", "application")]

    def request(_self, payload):
        calls.append(payload)
        assert payload == {"op": "list"}
        return {"modules": statuses}

    monkeypatch.setattr(ModuleCenter, "_request", request)
    return root, cfg, state, calls, statuses


def test_variable_directory_and_owned_assets_share_a_startup_snapshot(tmp_path, monkeypatch):
    root, cfg, policy, calls, _ = _configure(tmp_path, monkeypatch)
    _install(root, "recording_upload", "preprocessing")
    _install(root, "location_upload", "preprocessing")
    frontend = {"label": "Custom view", "view_id": "custom-view", "assets": ["view.js", "view.css"]}
    package = _install(
        root,
        "custom_module",
        "application",
        frontend=frontend,
        config={
            "api_key": {
                "type": "credential_ref",
                "label": "Private field",
                "description": "Don't return this declaration",
                "default": "env:TEST_PRIVATE_KEY",
            }
        },
    )
    (package / "view.js").write_text('window.EarWebModules.register("custom-view", {});')
    (package / "view.css").write_text("section {color: black;}")
    (package / "undeclared.js").write_text("// not advertised")
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        directory = client.get(DIRECTORY)
        assert directory.status_code == 200 and "TEST_PRIVATE_KEY" not in directory.text
        rows = {m["id"]: m for m in directory.json()["modules"]}
        assert rows == {
            "custom_module": {
                "id": "custom_module",
                "category": "application",
                "enabled": None,
                "revision": None,
                "pending": False,
                "state": "unknown",
                "manageable": False,
                "name": "custom_module",
                "description": "Installed presentation",
                "version": None,
                "frontend": frontend,
            },
        }
        assert (
            client.put(
                f"{DIRECTORY}/custom_module",
                headers={"Origin": ORIGIN},
                json={"enabled": True, "expected_revision": 1},
            ).status_code
            == 422
        )
        assert (
            client.put(
                f"{DIRECTORY}/librechat",
                headers={"Origin": ORIGIN},
                json={"enabled": True, "expected_revision": 1},
            ).status_code
            == 404
        )
        web = client.get(WEB_VIEWS)
        assert web.json() == {
            "modules": [{"id": "custom_module", "category": "application", "frontend": frontend}]
        }
        assert "TEST_PRIVATE_KEY" not in web.text
        assert calls == [{"op": "list"}]
        assert client.get("/v1/settings/modules").status_code == 404
        assert client.get("/v1/settings/navigation").json() == {
            "groups": [
                {
                    "id": "core",
                    "label": "核心",
                    "items": [
                        {"id": "collection-modules", "label": "采集渠道管理"},
                        {"id": "preprocessing-modules", "label": "预处理模块管理"},
                        {"id": "application-modules", "label": "应用管理"},
                    ],
                }
            ]
        }

        js_path = f"{ASSETS}/custom_module/view.js"
        js = client.get(js_path)
        assert js.status_code == 200 and js.content == (package / "view.js").read_bytes()
        assert js.headers["content-type"].startswith("text/javascript")
        assert js.headers["x-content-type-options"] == "nosniff"
        assert client.head(js_path).status_code == 200 and not client.head(js_path).content
        css = client.get(f"{ASSETS}/custom_module/view.css")
        assert css.content == (package / "view.css").read_bytes()
        assert css.headers["content-type"].startswith("text/css")
        for path in (
            f"{ASSETS}/custom_module/undeclared.js",
            f"{ASSETS}/custom_module/manifest.json",
            f"{ASSETS}/unknown/view.js",
            f"{ASSETS}/custom_module/%2e%2e/%2e%2e/recording.js",
            f"{ASSETS}/custom_module/%2e%2e%2fview.js",
            "/results/view.js",
        ):
            assert client.get(path).status_code == 404, path
        assert client.get(js_path, headers={"Origin": "http://localhost:18186"}).status_code == 403
        assert client.post(js_path, headers={"Origin": ORIGIN}).status_code == 405

        # Neither a retired result flag nor an unavailable policy file gates the Web shell.
        assert client.get(js_path).status_code == 200
        policy.unlink()
        assert client.get(js_path).status_code == 200
        assert client.get("/results/").status_code == 200
        assert client.get(WEB_VIEWS).json() == web.json()
        assert client.get("/modules/", follow_redirects=False).headers["location"] == (
            "/results/?view=settings&item=preprocessing-modules"
        )

        # A link substituted after startup is not served even under a valid catalog name.
        asset = package / "view.js"
        asset.unlink()
        asset.symlink_to(package / "undeclared.js")
        assert client.get(js_path).status_code == 404
        assert client.get(WEB_VIEWS).json() == {"modules": []}
        asset.unlink()
        asset.write_text("// restored asset")

        added = _install(
            root, "later_module", "preprocessing", frontend=frontend | {"view_id": "later"}
        )
        (added / "view.js").write_text("// installed later")
        (added / "view.css").write_text("/* installed later */")
        assert client.get(f"{ASSETS}/later_module/view.js").status_code == 404
        assert "later_module" not in client.get(WEB_VIEWS).text
        assert "later_module" not in client.get(DIRECTORY).text
        with TestClient(create_app(cfg), base_url=ORIGIN) as restarted:
            assert "later_module" in restarted.get(WEB_VIEWS).text
            assert "later_module" in restarted.get(DIRECTORY).text
            assert restarted.get(f"{ASSETS}/later_module/view.js").status_code == 200
        (added / "manifest.json").unlink()
        with TestClient(create_app(cfg), base_url=ORIGIN) as restarted:
            assert "later_module" not in restarted.get(WEB_VIEWS).text
            assert "later_module" not in restarted.get(DIRECTORY).text
            assert restarted.get(f"{ASSETS}/later_module/view.js").status_code == 404


def test_conflicting_runtime_category_and_duplicate_broker_entries_fail_closed(
    tmp_path, monkeypatch
):
    root, cfg, _, calls, statuses = _configure(tmp_path, monkeypatch)
    _install(root, "librechat", "application")
    statuses.append(_status("librechat", "preprocessing"))
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        failed = client.get(DIRECTORY)
        assert failed.status_code == 503 and failed.json()["code"] == "module_center_unavailable"
        fail_control = client.put(
            f"{DIRECTORY}/librechat",
            headers={"Origin": ORIGIN},
            json={"enabled": False, "expected_revision": 7},
        )
        assert fail_control.status_code == 503 and calls == [{"op": "list"}]
    # A valid broker subset projects only those with matching installed manifests.
    # A validated older results row is ignored, never rendered as an application.
    catalog = root / "installed_modules" / "librechat" / "manifest.json"
    catalog.write_text(catalog.read_text().replace("application", "preprocessing"))
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        assert [m["id"] for m in client.get(DIRECTORY).json()["modules"]] == ["librechat"]
        statuses.append(statuses[0])
        assert client.get(DIRECTORY).status_code == 503
        statuses.pop()
        statuses[0] = statuses[0] | {"pending": True}
        assert client.get(DIRECTORY).status_code == 503


def test_packaged_assets_use_only_the_owning_module_route():
    cfg = settings("http://127.0.0.1:9", public_origin=ORIGIN)
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        assert client.get("/v1/settings/navigation").json() == {"groups": []}
        for module_id, filenames in (
            ("location_upload", ("location-view.js", "location-view.css")),
            ("recording_upload", ("recording.js", "recording-view.js", "recording-view.css")),
        ):
            for filename in filenames:
                old = client.get(f"/results/{filename}")
                installed = client.get(f"{ASSETS}/{module_id}/{filename}")
                assert old.status_code == 404
                assert installed.status_code == 200
        assert client.get(f"{ASSETS}/recording_upload/recording-upload.js").status_code == 404


def test_packaged_collection_view_is_listed_but_does_not_add_settings_or_control(
    tmp_path, monkeypatch
):
    root, cfg, _, calls, statuses = _configure(tmp_path, monkeypatch)
    _install(root, "librechat", "preprocessing")
    statuses.append(_status("librechat", "preprocessing"))
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        directory_before = client.get(DIRECTORY).json()
        navigation_before = client.get("/v1/settings/navigation").json()
        assert directory_before["modules"][0]["id"] == "librechat"

    module_id = "device_monitor"
    frontend = {
        "label": "Monitor",
        "view_id": "monitor",
        "assets": ["monitor.js"],
        "rail_icon": "pin",
    }
    package = _install(root, module_id, "collection", frontend=frontend)
    web = root / "web_modules/collection" / module_id / "web"
    web.parent.mkdir(parents=True)
    package.rename(web)
    script = 'window.EarWebModules.register("monitor", {mount() {}});'
    (web / "monitor.js").write_text(script)
    (web / "undeclared.js").write_text("// not a bundle asset")

    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        assert client.get(WEB_VIEWS).json() == {
            "modules": [{"id": module_id, "category": "collection", "frontend": frontend}]
        }
        asset = client.get(f"{ASSETS}/{module_id}/monitor.js")
        assert asset.status_code == 200 and asset.text == script
        assert client.get(f"{ASSETS}/{module_id}/undeclared.js").status_code == 404
        rows = {row["id"]: row for row in client.get(DIRECTORY).json()["modules"]}
        assert rows.pop(module_id) == {
            "id": module_id,
            "category": "collection",
            "enabled": None,
            "revision": None,
            "pending": False,
            "state": "unknown",
            "name": module_id,
            "description": "Installed presentation",
            "version": None,
            "manageable": False,
            "frontend": {k: v for k, v in frontend.items() if k != "rail_icon"},
        }
        assert list(rows.values()) == directory_before["modules"]
        assert client.get("/v1/settings/navigation").json() == navigation_before
        assert (
            client.put(
                f"{DIRECTORY}/{module_id}",
                headers={"Origin": ORIGIN},
                json={"enabled": True, "expected_revision": 1},
            ).status_code
            == 422
        )
        assert calls == [{"op": "list"}, {"op": "list"}]


NAVIGATION = "/v1/settings/navigation"
_CONFIG = {
    "api_key": {
        "type": "credential_ref",
        "label": "Private field",
        "description": "Private declaration",
        "default": "env:SETTINGS_FIXTURE_KEY",
    }
}


def test_settings_adapters_are_separate_owned_presentation_capabilities(tmp_path, monkeypatch):
    root, cfg, policy, calls, _ = _configure(tmp_path, monkeypatch)
    business = {"label": "Reports", "view_id": "reports", "assets": ["reports.js"]}
    settings_frontend = {"label": "模块选项", "assets": ["settings.css", "settings.js"]}
    pre, apps = [], []
    for module_id, category, frontend, expected in (
        ("gps_tuning", "preprocessing", {}, pre),
        ("summary_reports", "application", business, apps),
    ):
        package = _install(
            root,
            module_id,
            category,
            frontend=frontend | {"settings": settings_frontend},
            config=_CONFIG,
        )
        (package / "settings.css").write_text(".fixture { color: black; }")
        (package / "settings.js").write_text(
            f'window.EarWebModules.register("settings-{module_id}", {{mount() {{}}}});'
        )
        expected.append(
            {**settings_frontend, "id": f"settings-{module_id}", "module_id": module_id}
        )
    (package / "reports.js").write_text('window.EarWebModules.register("reports", {mount() {}});')

    expected_groups = [
        {"id": "preprocessing-settings", "label": "预处理模块设置", "items": pre},
        {"id": "application-settings", "label": "应用设置", "items": apps},
    ]
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        navigation = client.get(NAVIGATION)
        core, *module_groups = navigation.json()["groups"]
        assert core["id"] == "core" and module_groups == expected_groups
        assert not calls and "SETTINGS_FIXTURE_KEY" not in navigation.text
        assert client.get("/v1/settings/modules").status_code == 404

        for group in module_groups:
            (item,) = group["items"]
            assert client.get(f"/results/?view=settings&item={item['id']}").status_code == 200
            for name in item["assets"]:
                asset = client.get(f"{ASSETS}/{item['module_id']}/{name}")
                assert asset.status_code == 200
                assert asset.headers["x-content-type-options"] == "nosniff"
                if name.endswith(".js"):
                    assert f'"{item["id"]}"' in asset.text
        assert client.get(f"{ASSETS}/unknown/settings.js").status_code == 404
        assert client.get("/results/settings.css").status_code == 404
        directory = {row["id"]: row for row in client.get(DIRECTORY).json()["modules"]}
        assert directory["gps_tuning"]["frontend"] is None
        assert directory["summary_reports"]["frontend"] == business
        assert calls == [{"op": "list"}]

        gps_asset = root / "installed_modules/gps_tuning/settings.js"
        gps_asset.unlink()
        gps_asset.symlink_to(package / "settings.js")
        assert client.get(f"{ASSETS}/gps_tuning/settings.js").status_code == 404
        assert client.get(NAVIGATION).json()["groups"] == [core, expected_groups[1]]
        gps_asset.unlink()
        gps_asset.write_text('window.EarWebModules.register("settings-gps_tuning", {mount() {}});')

        policy.unlink()
        assert client.get(NAVIGATION).json()["groups"] == [core, *expected_groups]
        assert client.get(f"{ASSETS}/summary_reports/settings.js").status_code == 200
        assert client.get("/modules/", follow_redirects=False).status_code == 307
        assert client.get(WEB_VIEWS).json() == {
            "modules": [{"id": "summary_reports", "category": "application", "frontend": business}]
        }

    normal = settings(
        "http://127.0.0.1:9", public_origin=ORIGIN, module_settings_file=tmp_path / "settings.json"
    )
    with TestClient(create_app(normal), base_url=ORIGIN) as client:
        assert client.get(NAVIGATION).json()["groups"] == expected_groups
        assert client.get(f"{ASSETS}/summary_reports/settings.js").status_code == 200
        assert client.get("/v1/settings/modules/summary_reports").status_code == 401
        assert not normal.module_settings_file or not normal.module_settings_file.exists()


@pytest.mark.parametrize(
    ("config", "assets", "error"),
    [
        ({}, ["settings.js"], "invalid module manifest"),
        (_CONFIG, [], "invalid module manifest"),
        (_CONFIG, ["settings.css"], "invalid module manifest"),
        (_CONFIG, ["../settings.js"], "invalid module manifest"),
        (_CONFIG, ["settings.js", "settings.js"], "invalid module manifest"),
        (_CONFIG, ["settings.js"], "unsafe or missing asset"),
    ],
)
def test_settings_adapter_requires_own_config_and_safe_installed_assets(
    tmp_path, monkeypatch, config, assets, error
):
    root, cfg, _, _, _ = _configure(tmp_path, monkeypatch)
    _install(
        root,
        "custom",
        "application",
        config=config,
        frontend={"settings": {"label": "Custom settings", "assets": assets}},
    )
    with pytest.raises(ValueError, match=error):
        create_app(cfg)
