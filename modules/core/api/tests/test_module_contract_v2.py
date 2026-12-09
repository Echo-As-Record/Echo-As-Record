"""Module author and host validate the same declaration without granting capabilities."""

import json
from pathlib import Path

import pytest
from ear_api.managed_extensions import load_managed_catalog
from ear_api.module_manifests import discover_installed_modules, discover_internal_modules
from ear_module_sdk.module_contract import InternalManifest, ModuleManifest
from pydantic import ValidationError


def decoder():
    return {
        "api_version": 2,
        "metadata": {
            "id": "example",
            "name": "Example",
            "description": "Fixture",
            "category": "preprocessing",
            "version": "1.0",
        },
        "contract": {
            "accepts_materials": [{"kind": "sample", "version": 1}],
            "produces_records": ["example_record"],
            "handler": "material_worker_v1",
        },
        "settings": {"version": 1, "fields": {}},
    }


def test_shared_contract_and_host_use_identical_validated_registration(tmp_path, monkeypatch):
    root = tmp_path / "packages"
    package = root / "example"
    package.mkdir(parents=True, mode=0o700)
    manifest = decoder() | {"requests": ["storage_read"]}
    (package / "manifest.json").write_text(json.dumps(manifest))
    parsed = ModuleManifest.model_validate(manifest)
    assert parsed.frontend is None
    assert "example" not in load_managed_catalog(root, ())  # even with a request
    assert load_managed_catalog(root, ["example"])["example"].manifest == parsed
    assert all(m.manifest.api_version == 2 for m in discover_installed_modules().values())
    # A newly packaged official module has exactly the same manifest at its root.
    # No Web assets, hardcoded aliases or prewired host launch commands needed.
    native = tmp_path / "api" / "web_modules" / "preprocessing" / "example"
    native.mkdir(parents=True)
    (native / "manifest.json").write_text(json.dumps(manifest))
    assert discover_installed_modules(tmp_path / "api")["example"].manifest == parsed
    monkeypatch.setattr("ear_api.module_manifests._PACKAGE_DIR", tmp_path / "api")
    assert not load_managed_catalog(None, ())
    granted = load_managed_catalog(None, ["example"])
    assert granted["example"].external and granted["example"].manifest == parsed
    (native / "web").mkdir()
    (native / "web/manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="ambiguous module registration"):
        discover_installed_modules(tmp_path / "api")


@pytest.mark.parametrize(
    "change",
    [
        "missing_fields",
        "wrong_category",
        "version",
        "settings",
        "job_command",
        "duplicate",
        "version_bool",
        "incomplete_web",
    ],
)
def test_invalid_category_and_common_fields_rejected(change):
    manifest = decoder()
    match change:
        case "missing_fields":
            del manifest["contract"]["produces_records"]
        case "wrong_category":
            manifest["metadata"]["category"] = "collection"
        case "version":
            del manifest["metadata"]["version"]
        case "settings":
            del manifest["settings"]
        case "job_command":
            manifest["contract"]["handler"] = "/tmp/start.sh"
        case "duplicate":
            manifest["contract"]["accepts_materials"] *= 2
        case "version_bool":
            manifest["contract"]["accepts_materials"][0]["version"] = True
        case "incomplete_web":
            manifest["metadata"]["category"] = "application"
            manifest["contract"] = {"entry": "web", "reads_records": []}
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(manifest)


def test_internal_registration_uses_common_fields_but_is_not_an_extension():
    internal = discover_internal_modules()
    assert set(internal) == {
        "api",
        "materials",
        "device_exchange",
        "ingest",
        "dependency",
        "llm_gateway",
        "storage",
        "activity",
    }
    assert set(internal).isdisjoint(discover_installed_modules())
    data = decoder()
    del data["contract"]
    for category in ("core", "extraction"):
        data["metadata"]["category"] = category
        assert InternalManifest.model_validate(data).metadata.category == category
        with pytest.raises(ValidationError):
            ModuleManifest.model_validate(data)


def test_domain_ownership_and_registry_projection_are_explicit_without_granting_reads():
    from ear_module_sdk.module_contract import Application, Preprocessing

    catalog = discover_installed_modules()
    recording = catalog["recording_upload"].manifest.contract
    location = catalog["location_upload"].manifest.contract
    app = catalog["sequential_records"].manifest.contract
    assert isinstance(recording, Preprocessing) and isinstance(location, Preprocessing)
    assert {"person", "person_attribution"} == set(recording.domain_records)
    assert not recording.publishes("gps_point") and not recording.publishes("place")
    (legacy,) = recording.compatibility_outputs
    assert (legacy.material.kind, legacy.material.version) == ("legacy_ear_evidence", 1)
    assert set(legacy.records) == {"gps_point", "phone_info"}
    assert location.publishes("gps_point")
    assert set(location.domain_records) == {"gps_geocode", "place", "place_attribution"}
    assert isinstance(app, Application) and app.reads_record_classes == ("sequential_record",)
    assert app.reads_records == ()  # no generic table reader
    with pytest.raises(ValidationError):
        Application.model_validate(
            {"entry": "service", "reads_records": [], "reads_record_classes": ["*"]}
        )


def test_example_packages_are_portable_without_core_imports():
    fixtures = Path(__file__).resolve().parents[4] / "tests/managed_extension_fixtures"
    manifests = [
        ModuleManifest.model_validate_json(path.read_bytes())
        for path in fixtures.glob("*/manifest.json")
    ]
    assert {m.metadata.category for m in manifests} == {
        "collection",
        "preprocessing",
        "application",
    }
    assert all(m.api_version == 2 for m in manifests)
