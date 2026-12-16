"""Replacement release policies cannot silently expand grants or lose provenance."""

import json
import runpy
from pathlib import Path

import pytest

from deploy.portable.native import ear_native_pack as native

KEY = "recording_upload"
GRANTS = "module-grants.json"


@pytest.fixture
def updates(monkeypatch):
    root = Path(native.__file__).parent
    monkeypatch.syspath_prepend(str(root))
    return runpy.run_path(str(root / "build_processor.py"))


def _grant(stamp):
    return {
        "accept_new": True,
        "services": {"storage.recording_publish": 1, "material.recording_audio": 1},
        "materials": "if_installed",
        "options": {"sha256": stamp, "cuda": False},
    }


def _store(root, modules):
    (root / GRANTS).write_text(json.dumps({"version": 2, "modules": modules}))


def test_update_refuses_to_drop_old_transcript_versions_or_add_an_app(tmp_path, updates):
    base = tmp_path / "host"
    stage = tmp_path / "stage"
    base.mkdir()
    stage.mkdir()
    before, after = "a" * 64, "b" * 64
    old = {KEY: _grant(before)}
    new = {KEY: _grant(after)}
    _store(base, old)
    _store(stage, new)
    update = updates["compose_update"]
    update(base, stage)
    assert json.loads((stage / GRANTS).read_bytes())["modules"] == new
    old["activity"] = {
        "accept_new": True,
        "options": {"recording_profile": "local-" + before},
        "services": {"storage.transcript_extraction": 1, "model.generate": 1},
    }
    _store(base, old)
    orig = (base / GRANTS).read_bytes()
    update(base, stage)
    assert (base / GRANTS).read_bytes() == orig
    updated = json.loads((stage / GRANTS).read_bytes())["modules"]
    assert updated[KEY] == new[KEY]
    assert updated["activity"]["services"] == old["activity"]["services"]
    assert updated["activity"]["options"] == {
        "recording_profile": "local-" + after,
        "previous_recording_sha256": before,
    }
    _store(base, updated)
    _store(stage, {KEY: _grant("c" * 64)})
    with pytest.raises(ValueError, match="transcript versions"):
        update(base, stage)
    old[KEY]["services"].pop("material.recording_audio")
    _store(base, old)
    with pytest.raises(ValueError, match="previous recording grant"):
        update(base, stage)


@pytest.mark.parametrize("changed", ["ARCHITECTURE", "SOURCE_COMMIT", GRANTS, "restricted.py"])
def test_approval_table_is_host_specific(tmp_path, changed):
    root = tmp_path / "stage"
    root.mkdir()
    (root / "example").write_text("fixture")
    with (tmp_path / "archive").open("xb") as package:
        native.pack(root, tmp_path, package, identifier=KEY, media=False)
    (tmp_path / changed).write_bytes(b"inconsistent host")
    with pytest.raises(ValueError, match=r"unsupported|unsafe native release policy"):
        native.Slot(tmp_path, tmp_path)


def test_detached_wheel_preserves_real_entries_without_build_venv_hashes(tmp_path, updates):
    site = tmp_path / "site"
    target = tmp_path / "processor"
    metadata = "ear_preprocess_recording-0.1.0.dist-info"
    for name in ("ear_adapter", "ear_recording_attribution", metadata):
        (site / name).mkdir(parents=True)
    record = site / metadata / "RECORD"
    adapter = site / "ear_adapter/__init__.py"
    adapter.touch()
    rows = f"ear_adapter/__init__.py,sha256=fixture,0\n{metadata}/RECORD,,\n"
    record.write_text("../../../bin/ear-native-worker,sha256=temporary,7\n" + rows)
    updates["detach_provider"](site, target)
    assert not list(site.iterdir())
    assert (target / "site" / metadata / "RECORD").read_text() == rows
    assert (target / "installed_modules/recording_upload/manifest.json").is_file()


def test_update_rejects_partially_replaced_policy(tmp_path, updates):
    base = tmp_path / "host"
    source = tmp_path / "processor"
    base.mkdir()
    source.mkdir()
    (base / "ARCHITECTURE").write_text(updates["native_target"]())
    with (tmp_path / "package").open("xb") as out:
        native.pack(source, base, out, identifier=KEY, media=False)
    (base / GRANTS).write_text("{}")
    with pytest.raises(ValueError, match="approved host"):
        updates["build"](base, tmp_path / "new", None)
    assert not (tmp_path / "new").exists()
