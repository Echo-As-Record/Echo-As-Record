"""The public composition API re-exports owner types without importing service code."""

from importlib import import_module

import pytest


@pytest.mark.parametrize(
    ("legacy", "owner", "names"),
    [
        ("ear_contracts.base", "ear_contract_primitives.base", ["Id", "new_id", "format_utc"]),
        ("ear_contracts.records", "ear_contract_primitives.file_ref", ["FileRef"]),
        ("ear_contracts.records", "ear_location_contracts.geocode", ["Coordinate", "Geocode"]),
        (
            "ear_contracts.location_upload",
            "ear_location_contracts.location_upload",
            ["LocationPoint", "LocationUpload", "CHANNEL", "ADAPTER_VERSION"],
        ),
        (
            "ear_contracts.native_audio",
            "ear_recording_contracts.native_audio",
            ["NATIVE_PROFILE", "NATIVE_ADAPTER_VERSION", "native_input_key"],
        ),
        ("ear_contracts.native_audio", "ear_contract_primitives.ids", ["deterministic_id"]),
        ("ear_contracts.optional_sources", "ear_librechat_contracts.chat", ["CHAT_TYPES"]),
    ],
)
def test_legacy_paths_reexport_the_owned_contract(
    legacy: str, owner: str, names: list[str]
) -> None:
    exposed, original = import_module(legacy), import_module(owner)
    for name in names:
        assert getattr(exposed, name) is getattr(original, name)
