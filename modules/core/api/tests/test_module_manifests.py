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


def test_manifest_sections_and_config_is_not_exposed():
    entry = discover_installed_modules()["activity_notes"].manifest
    data = entry.model_dump()
    assert set(data) == {
        "api_version",
        "metadata",
        "config",
        "frontend",
        "settings",
        "contract",
        "bindings",
    }
    assert "bindings" not in entry.presentation()
    assert data["bindings"]["version"] == 1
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
    assert {"recording", "location"}.isdisjoint(catalog)
    recording = catalog["recording_upload"]
    assert recording.manifest.metadata.id == "recording_upload"
    assert recording.directory.parts[-3:] == ("preprocessing", "recording", "web")
    assert recording.manifest.presentation()["frontend"] == {
        "label": "打开录音上传",
        "path": "/recording-upload/",
        "view_id": "recording",
        "assets": ["recording.js", "recording-view.js", "recording-view.css"],
    }
    assert recording.asset_file("recording.js") == recording.directory / "recording.js"
    assert recording.asset_file("recording-upload.js") is None
    location = catalog["location_upload"]
    assert location.manifest.metadata.id == "location_upload"
    assert location.directory.parts[-3:] == ("preprocessing", "location", "web")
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
        assert app.web_view() == {
            "id": app_id,
            "category": "application",
            "frontend": expected
            | {"rail_icon": "calendar" if app_id == "activity_notes" else "sequence"},
        }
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


@pytest.mark.parametrize("icon", ["constructor", "<svg />", "MICROPHONE", False, ["calendar"]])
def test_rail_icon_requires_an_allowlisted_token(icon):
    with pytest.raises(ValidationError):
        ModuleFrontend.model_validate(
            {"label": "Report", "view_id": "report", "assets": ["view.js"], "rail_icon": icon}
        )


def test_rail_icon_requires_a_hosted_bundle():
    with pytest.raises(ValidationError, match="rail icon requires a hosted view bundle"):
        ModuleFrontend(label="Report", path="/report/", rail_icon="calendar")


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
@pytest.mark.parametrize(
    "directory, category, module_id",
    [
        ("applications/report", "application", "report"),
        ("collection/device_monitor", "collection", "device_monitor"),
        ("collection/legacy_ear", "collection", "legacy_ear"),
        ("collection/librechat", "collection", "collect_librechat"),
        ("preprocessing/librechat", "preprocessing", "librechat"),
        ("preprocessing/recording", "preprocessing", "recording_upload"),
        ("preprocessing/location", "preprocessing", "location_upload"),
    ],
)
def test_module_owned_discovery_is_anchored_and_validated(
    tmp_path, monkeypatch, editable, directory, category, module_id
):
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
    foreign_web = cwd / "modules" / directory / "web"
    foreign_web.mkdir(parents=True)
    (foreign_web / "manifest.json").write_text("{}")
    monkeypatch.chdir(cwd)

    web = modules / directory / "web"
    web.mkdir(parents=True)
    manifest = web / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "metadata": {
                    "name": "Reports",
                    "description": "Example",
                    "category": category,
                    "id": module_id,
                },
                "frontend": {"label": "Reports", "view_id": "report", "assets": ["view.js"]},
            }
        )
    )
    asset = web / "view.js"
    asset.write_text("// report")
    (web / "hidden.js").write_text("// undeclared")
    catalog = discover_installed_modules()
    if module_id in {"legacy_ear", "collect_librechat", "librechat"}:
        assert not catalog  # Stale wheel assets must not resurrect a retired module.
        return
    assert list(catalog) == [module_id]
    assert catalog[module_id].web_view() == {
        "id": module_id,
        "category": category,
        "frontend": {"label": "Reports", "view_id": "report", "assets": ["view.js"]},
    }
    assert catalog[module_id].asset_file("view.js") == asset
    assert catalog[module_id].asset_file("hidden.js") is None

    original = manifest.read_text()
    wrong_category = "application" if category != "application" else "preprocessing"
    manifest.write_text(
        original.replace(f'"category": "{category}"', f'"category": "{wrong_category}"')
    )
    with pytest.raises(ValueError, match="category does not match"):
        discover_installed_modules()
    slug = web.parent.name
    wrong_id = slug if slug != module_id else "renamed"
    manifest.write_text(original.replace(f'"id": "{module_id}"', f'"id": "{wrong_id}"'))
    with pytest.raises(ValueError, match="id does not match"):
        discover_installed_modules()
    manifest.write_text(original)
    moved = tmp_path / "outside"
    web.rename(moved)
    web.symlink_to(moved, target_is_directory=True)
    assert catalog[module_id].asset_file("view.js") is None
    with pytest.raises(ValueError, match="unsafe Web module directory"):
        discover_installed_modules()


@pytest.mark.parametrize(
    "extra_frontend",
    [{"home": True}, {"settings": {"label": "Options", "assets": ["options.js"]}}],
)
def test_collection_business_views_cannot_change_home_or_add_settings(extra_frontend):
    with pytest.raises(ValidationError, match="collection views cannot declare home or settings"):
        ModuleManifest.model_validate(
            {
                "metadata": {
                    "id": "device_monitor",
                    "name": "Device Monitor",
                    "description": "Collection presentation",
                    "category": "collection",
                },
                "frontend": {
                    "label": "Monitor",
                    "view_id": "monitor",
                    "assets": ["monitor.js"],
                    **extra_frontend,
                },
            }
        )


def test_builtin_directory_entries_in_their_own_source_layouts():
    catalog = discover_installed_modules()
    layout = {
        "activity_notes": ("application", "applications", "activity_notes"),
        "raw_materials": ("client_support", "client_support", "raw_materials"),
        "sequential_records": ("application", "applications", "sequential_records"),
        "location_upload": ("preprocessing", "preprocessing", "location"),
        "recording_upload": ("preprocessing", "preprocessing", "recording"),
    }
    assert set(catalog) == set(layout)
    for module_id, (category, group, slug) in layout.items():
        module = catalog[module_id]
        assert module.manifest.metadata.category == category
        assert module.directory.parts[-3:] == (group, slug, "web")


@pytest.mark.parametrize(
    ("name", "extra"),
    [
        ("subject", {}),
        ("revision", {}),
        ("api_key", {}),
        ("key_ref", {"type": "credential_ref", "default": "env:VALUE"}),
        ("layout", {"choices": ["wide", "wide"]}),
        ("layout", {"choices": ["narrow"]}),
        ("layout", {"choices": ["wide", 1]}),
        ("layout", {"choices": ["wide", "too long"], "max_length": 4}),
        ("layout", {"type": "boolean", "default": True, "choices": ["wide"]}),
        ("layout", {"scope": "admin"}),
    ],
)
def test_scoped_manifest_rejects_reserved_names_and_invalid_choices(name, extra):
    base = {
        "scope": "account",
        "type": "string",
        "label": "Layout",
        "description": "Width",
        "default": "wide",
    }
    data = discover_installed_modules()["activity_notes"].manifest.model_dump()
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(
            data | {"settings": {"version": 1, "fields": {name: base | extra}}}
        )


@pytest.mark.parametrize("scope", ["system", "account"])
def test_settings_limit_and_config_overlap(scope):
    base = {"type": "string", "label": "Layout", "description": "Width", "default": "wide"}
    fields = {f"option_{i}": base | {"scope": scope} for i in range(16)}
    data = discover_installed_modules()["activity_notes"].manifest.model_dump() | {
        "settings": {"version": 1, "fields": fields}
    }
    ModuleManifest.model_validate(data)
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(data | {"config": {"option_0": base}})
    fields["another"] = base | {"scope": scope}
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(data)


def test_scoped_manifest_roundtrips_without_exposing_schemas_in_presentation():
    recording = discover_installed_modules()["recording_upload"].manifest
    data = recording.model_dump(mode="json")
    assert not recording.config and {f.scope for f in recording.settings.fields.values()} == {
        "system"
    }
    assert data["settings"]["fields"]["moss_device"]["choices"] == ["cpu", "cuda", "npu"]
    assert ModuleManifest.model_validate(data) == recording
    assert {"config", "settings"}.isdisjoint(recording.presentation())


@pytest.mark.parametrize(
    "name", ["../outside.json", "/outside.json", "manifest.json", "link.json", "absent.json"]
)
def test_settings_file_is_a_regular_package_sibling(tmp_path, name):
    package = _install(tmp_path, "example", settings_file=name)
    sibling = tmp_path / "outside.json"
    sibling.write_text('{"version":1,"fields":{}}')
    (package / "link.json").symlink_to(sibling)
    with pytest.raises(ValueError, match="invalid module manifest"):
        discover_installed_modules(tmp_path)


@pytest.mark.parametrize("extra", [{"admin_fields": {}}, {"user_fields": {}}])
@pytest.mark.parametrize(
    "declaration",
    [{}, {"settings": {"version": 1, "fields": {}}}, {"settings_file": "fields.json"}],
)
def test_legacy_scopes_are_rejected_even_used_alone(tmp_path, extra, declaration):
    package = _install(tmp_path, "example", **declaration, **extra)
    (package / "fields.json").write_text('{"version":1,"fields":{}}')
    with pytest.raises(ValueError, match="invalid module manifest"):
        discover_installed_modules(tmp_path)


def test_legacy_config_and_scoped_fields_validate_independently():
    data = discover_installed_modules()["recording_upload"].manifest.model_dump(mode="json")
    legacy = {
        "api_key": {
            "type": "credential_ref",
            "label": "Legacy deployment credential",
            "description": "An environment reference",
            "default": "env:EXAMPLE_KEY",
        }
    }
    manifest = ModuleManifest.model_validate(data | {"config": legacy})
    assert manifest.config["api_key"].default == "env:EXAMPLE_KEY"
    assert "api_key" not in manifest.settings.fields
    assert "config" not in manifest.presentation()


def test_published_service_binding_contract_matches_required_packages():
    from ear_api.module_manifests import discover_internal_modules
    from ear_module_sdk.bindings import Bindings
    from jsonschema import Draft202012Validator

    schema = (
        Path(__file__).resolve().parents[4] / "contracts/modules/service-bindings-v1.schema.json"
    )
    validator = Draft202012Validator(json.loads(schema.read_bytes()))
    catalog = {key: row.manifest for key, row in discover_installed_modules().items()}
    catalog.update(discover_internal_modules())
    for name in (
        "activity",
        "llm_gateway",
        "recording_upload",
        "activity_notes",
        "raw_materials",
        "sequential_records",
    ):
        bindings = catalog[name].bindings
        assert bindings is not None
        validator.validate(bindings.model_dump(mode="json"))
    for spec in (
        {"name": "a.lookup", "version": True},
        {"name": "http://somewhere", "version": 1},
        {"name": "a.lookup", "version": 1, "token": "must-not-accept"},
    ):
        raw = {"version": 1, "requires": [spec]}
        assert not validator.is_valid(raw)
        with pytest.raises(ValidationError):
            Bindings.model_validate(raw)
