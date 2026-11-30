import json
from pathlib import Path

import pytest
from ear_api.module_manifests import ModuleFrontend, ModuleManifest, discover_installed_modules
from pydantic import ValidationError


def _install(root: Path, module_id: str, **entry) -> Path:
    package = root / "installed_modules" / module_id
    package.mkdir(parents=True)
    (package / "manifest.json").write_text(
        json.dumps(
            {
                "metadata": {
                    "id": module_id,
                    "name": "Example",
                    "description": "Installed module",
                    "category": "preprocessing",
                },
                **entry,
            }
        ),
        encoding="utf-8",
    )
    return package


@pytest.mark.parametrize(
    "path",
    ["//outside.invalid/", "/foo/../", "/%2ffoo/", "https://outside.invalid/", "/results/?q=a"],
)
def test_frontend_is_only_a_local_page(path):
    with pytest.raises(ValidationError):
        ModuleFrontend(label="Example", path=path)


@pytest.mark.parametrize(
    "assets",
    [
        [],
        ["view.js", "view.js"],
        ["styles.css"],
        ["outside/view.js"],
        ["https://outside.invalid/view.js"],
        ["../view.js"],
        ["%2e%2e.js"],
        ["view.JS"],
        ["view.js?version=1"],
        ["view.js\n"],
        ["view.html"],
        ["view.js", 42],
    ],
)
def test_assets_are_unique_literal_css_js_basenames(assets):
    with pytest.raises(ValidationError):
        ModuleFrontend.model_validate({"label": "Example", "view_id": "new-view", "assets": assets})


def test_only_three_manifest_sections_and_config_is_not_exposed():
    entry = discover_installed_modules()["activity_notes"].manifest
    data = entry.model_dump()
    assert set(data) == {"metadata", "config", "frontend"}
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(data | {"runtime": "execute"})
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(data | {"read_types": ["activity"]})
    data["config"] = {
        "layout": {
            "type": "string",
            "default": "wide",
            "label": "Layout",
            "description": "Reading layout",
        }
    }
    assert "config" not in ModuleManifest.model_validate(data).presentation()
    data["config"]["api_key"] = data["config"].pop("layout")
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(data)


def test_packaged_frontends_preserve_existing_links_and_own_their_assets():
    with pytest.raises(ValidationError):
        ModuleFrontend(label="Example")
    with pytest.raises(ValidationError):
        ModuleFrontend(label="Example", path="/results/", assets=("view.js",))
    catalog = discover_installed_modules()
    recording = catalog["recording_upload"]
    assert recording.manifest.presentation()["frontend"] == {
        "label": "打开录音上传",
        "path": "/recording-upload/",
        "view_id": "recording",
        "assets": ["recording.js", "recording-view.js", "recording-view.css"],
    }
    assert recording.asset_file("recording.js") == recording.directory / "recording.js"
    assert recording.asset_file("recording-upload.js") is None
    location = catalog["location_upload"]
    assert location.manifest.presentation()["frontend"] == {
        "label": "打开位置上传",
        "view_id": "location",
        "assets": ["location-view.js", "location-view.css"],
    }
    assert location.asset_file("location-view.js") == location.directory / "location-view.js"
    assert "results" not in catalog
    for app_id, label in (("activity_notes", "活动与笔记"), ("sequential_records", "时序记录")):
        app = catalog[app_id]
        view_id = app_id.replace("_", "-")
        filename = f"{view_id}.js"
        expected = {"label": label, "view_id": view_id, "assets": [filename]}
        if app_id == "activity_notes":
            expected["home"] = True
        assert app.manifest.presentation()["frontend"] == expected
        assert app.web_view() == {"id": app_id, "category": "application", "frontend": expected}
        assert app.asset_file(filename) == app.directory / filename


@pytest.mark.parametrize("home", [True, 1, "true"])
def test_home_must_be_a_boolean_and_requires_a_shell_bundle(home):
    with pytest.raises(ValidationError):
        ModuleFrontend.model_validate({"label": "Example", "path": "/report/", "home": home})
    if type(home) is not bool:
        with pytest.raises(ValidationError):
            ModuleFrontend.model_validate(
                {"label": "Example", "view_id": "report", "assets": ["report.js"], "home": home}
            )


def test_new_modules_discovered_and_duplicate_ids_and_views_rejected(tmp_path):
    first = _install(tmp_path, "custom", frontend={"label": "New", "view_id": "new-view"})
    assert list(discover_installed_modules(tmp_path)) == ["custom"]
    # An unrelated file and similar nested layout cannot register a module.
    (tmp_path / "manifest.json").write_text("{}")
    assert list(discover_installed_modules(tmp_path)) == ["custom"]
    second = tmp_path / "web_modules/preprocessing/custom/web"
    second.mkdir(parents=True)
    duplicate = second / "manifest.json"
    manifest = (first / "manifest.json").read_text()
    duplicate.write_text(manifest)
    with pytest.raises(ValueError, match="duplicate module id"):
        discover_installed_modules(tmp_path)
    other = second.parent.with_name("other")
    second.parent.rename(other)
    (other / "web/manifest.json").write_text(manifest.replace('"custom"', '"other"'))
    with pytest.raises(ValueError, match="duplicate module view id"):
        discover_installed_modules(tmp_path)


@pytest.mark.parametrize(
    "content",
    [
        b'{"metadata":{},"metadata":{}}',
        b'{"metadata":null,"config":{"default":NaN}}',
        b" " * (16 * 1024) + b"{}",
        b'{"config":' + b"[" * 1200 + b"0" + b"]" * 1200 + b"}",
        '{"metadata":{}}'.encode("utf-16"),
    ],
)
def test_manifest_files_require_bounded_strict_utf8_json(tmp_path, content):
    package = _install(tmp_path, "custom")
    path = package / "manifest.json"
    path.write_bytes(content)
    with pytest.raises(ValueError, match="invalid module manifest"):
        discover_installed_modules(tmp_path)


def test_catalog_limits_and_directory_identity(tmp_path):
    package = _install(tmp_path, "custom")
    package.rename(package.with_name("mismatched"))
    with pytest.raises(ValueError, match="does not match"):
        discover_installed_modules(tmp_path)
    package.with_name("mismatched").rename(package)
    for n in range(31):
        _install(tmp_path, f"module_{n}")
    assert len(discover_installed_modules(tmp_path)) == 32
    _install(tmp_path, "excess")
    with pytest.raises(ValueError, match="too many"):
        discover_installed_modules(tmp_path)


def test_symlinked_manifests_and_foreign_or_missing_assets_are_rejected(tmp_path):
    package = _install(
        tmp_path,
        "custom",
        frontend={"label": "New", "view_id": "custom", "assets": ["view.js"]},
    )
    other = _install(tmp_path, "other")
    with pytest.raises(ValueError, match="unsafe or missing asset"):
        discover_installed_modules(tmp_path)
    (other / "view.js").write_text("// another module's file")
    asset = package / "view.js"
    asset.symlink_to(other / "view.js")
    with pytest.raises(ValueError, match="unsafe or missing asset"):
        discover_installed_modules(tmp_path)
    asset.unlink()
    asset.mkdir()
    with pytest.raises(ValueError, match="unsafe or missing asset"):
        discover_installed_modules(tmp_path)
    asset.rmdir()
    asset.write_text("// own file")
    manifest = package / "manifest.json"
    manifest.unlink()
    manifest.symlink_to(other / "manifest.json")
    with pytest.raises(ValueError, match="unsafe module manifest"):
        discover_installed_modules(tmp_path)


@pytest.mark.parametrize("editable", [False, True], ids=["wheel", "editable"])
def test_module_owned_discovery_is_anchored_and_validated(tmp_path, monkeypatch, editable):
    if editable:
        (tmp_path / "pyproject.toml").touch()
        root = tmp_path / "modules/core/api/src/ear_api"
        modules = tmp_path / "modules"
    else:
        root = tmp_path / "site-packages/ear_api"
        modules = root / "web_modules"
    root.mkdir(parents=True)
    monkeypatch.setattr("ear_api.module_manifests._PACKAGE_DIR", root)
    cwd = tmp_path / "unrelated"
    cwd.mkdir()
    (cwd / "modules/applications/foreign/web").mkdir(parents=True)
    (cwd / "modules/applications/foreign/web/manifest.json").write_text("{}")
    monkeypatch.chdir(cwd)

    web = modules / "applications/report/web"
    web.mkdir(parents=True)
    (web.parent / "manifest.json").write_text("{}")
    manifest = web / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "metadata": {
                    "name": "Reports",
                    "description": "Example",
                    "category": "application",
                    "id": "report",
                },
                "frontend": {"label": "Reports", "view_id": "report", "assets": ["view.js"]},
            }
        )
    )
    asset = web / "view.js"
    asset.write_text("// report")
    (web / "hidden.js").write_text("// undeclared")
    catalog = discover_installed_modules()
    assert list(catalog) == ["report"]
    assert catalog["report"].asset_file("view.js") == asset
    assert catalog["report"].asset_file("hidden.js") is None

    original = manifest.read_text()
    manifest.write_text(original.replace('"application"', '"preprocessing"'))
    with pytest.raises(ValueError, match="category does not match"):
        discover_installed_modules()
    manifest.write_text(original.replace('"id": "report"', '"id": "renamed"'))
    with pytest.raises(ValueError, match="id does not match"):
        discover_installed_modules()
    manifest.write_text(original)
    moved = tmp_path / "outside"
    web.rename(moved)
    web.symlink_to(moved, target_is_directory=True)
    assert catalog["report"].asset_file("view.js") is None
    with pytest.raises(ValueError, match="unsafe Web module directory"):
        discover_installed_modules()
