"""Release adapters are optional. A browser manifest cannot become a Python hook."""

from importlib.metadata import EntryPoint
from types import SimpleNamespace

import pytest
from ear_api import builtins


def test_duplicate_or_callable_provider_is_rejected(monkeypatch):
    entry = EntryPoint(name="example", value="example.public", group="ear.builtin.v1")
    callable_entry = EntryPoint(
        name="example", value="example.public:start", group="ear.builtin.v1"
    )
    for entries in ((entry, entry), (callable_entry,)):
        monkeypatch.setattr(builtins, "entry_points", lambda *, group, rows=entries: rows)
        with pytest.raises(ValueError, match="ambiguous"):
            builtins._installed.__wrapped__()


def test_manifests_cannot_load_python_or_override_a_reserved_adapter(monkeypatch):
    monkeypatch.setattr(
        builtins, "_installed", lambda: {"unknown_app": None, "recording_upload": None}
    )
    monkeypatch.setattr(builtins, "provider", lambda _: pytest.fail("loaded an external adapter"))
    assert (
        builtins.mount_http(
            None,
            catalog={"recording_upload": SimpleNamespace(external=True)},
            enabled=lambda _: True,
        )
        == {}
    )


def test_runtime_report_does_not_treat_availability_as_a_grant():
    assert builtins.Capability(False, lambda: True).status() == (False, "runtime_not_configured")
    assert builtins.Capability(True).status() == (True, "admission_configured")
    assert builtins.Capability(True, lambda: True).status() == (True, "module_ready")

    def interrupted():
        raise OSError

    assert builtins.Capability(True, interrupted).status() == (False, "runtime_not_ready")


def test_only_recording_hook_receives_its_own_setting_reader(monkeypatch):
    catalog = {
        name: SimpleNamespace(
            external=False,
            manifest=SimpleNamespace(metadata=SimpleNamespace(category="preprocessing")),
        )
        for name in ("location_upload", "recording_upload")
    }
    seen = {}

    def adapter(name):
        def mount(app, **kwargs):
            seen[name] = kwargs

        return SimpleNamespace(mount_http=mount)

    monkeypatch.setattr(builtins, "_installed", lambda: catalog)
    monkeypatch.setattr(builtins, "provider", adapter)
    builtins.mount_http(
        None, catalog=catalog, enabled=lambda _: True, bind_settings=lambda module: lambda: module
    )
    assert "task_settings" not in seen["location_upload"]
    assert seen["recording_upload"]["task_settings"]() == "recording_upload"
    assert all("bind_settings" not in props for props in seen.values())
