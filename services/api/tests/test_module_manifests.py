import pytest
from ear_api.module_manifests import (
    BUILTIN_MANIFESTS,
    ModuleFrontend,
    ModuleManifest,
    register_manifests,
)
from pydantic import ValidationError


@pytest.mark.parametrize(
    "path",
    ["//outside.invalid/", "/foo/../", "/%2ffoo/", "https://outside.invalid/", "/results/?q=a"],
)
def test_frontend_is_only_a_local_page(path):
    with pytest.raises(ValidationError):
        ModuleFrontend(label="Example", path=path)


def test_only_three_manifest_sections_and_config_is_not_exposed():
    entry = BUILTIN_MANIFESTS["results"]
    d = entry.model_dump()
    assert set(d) == {"metadata", "config", "frontend"}
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(d | {"runtime": "execute"})
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(d | {"read_types": ["activity"]})
    d["config"] = {
        "layout": {
            "type": "string",
            "default": "wide",
            "label": "Layout",
            "description": "Reading layout",
        }
    }
    assert "config" not in ModuleManifest.model_validate(d).presentation()
    d["config"]["api_key"] = d["config"].pop("layout")
    with pytest.raises(ValidationError):
        ModuleManifest.model_validate(d)
    with pytest.raises(ValueError, match="duplicate"):
        register_manifests([entry, entry])
