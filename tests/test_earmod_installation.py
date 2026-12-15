"""Release trust, immutable contents, namespace and offline registry boundaries."""

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from ear_api import earmod, official_apps

from tools.build_earmod import build

APP = "sequential_records"


def _digest(blob):
    return hashlib.sha256(blob).hexdigest()


def _contents(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        return {key: z.read(key) for key in z.namelist()}


def _pack(contents):
    contents.pop("integrity.json", None)
    contents["integrity.json"] = earmod.integrity(contents)
    return earmod.archive(contents)


def test_reproducible_offline_bundle():
    blob = build(APP)
    assert build(APP) == blob
    package = earmod.load(blob, _digest(blob))
    assert package.identifier == APP
    assert package.provider == "ear_sequential_records.http_routes"
    assert set(package.assets) == {"manifest.json", "sequential-records.js"}
    with pytest.raises(ValueError):
        build("unapproved")
    with pytest.raises(ValueError):
        earmod.load(blob + b"!", _digest(blob))


@pytest.mark.parametrize(
    "change", ["traverse", "undeclared", "wheel", "provider", "content", "compression", "identity"]
)
def test_reject_malformed_packages_even_with_matching_outer_digest(change):
    contents = _contents(build(APP))
    if change in ("traverse", "undeclared"):
        contents["../test" if change == "traverse" else "web/extra.js"] = b"/* extra */"
    if change in ("wheel", "provider"):
        key = next(k for k in contents if k.endswith(".whl"))
        wheel = _contents(contents[key])
        record = next(k for k in wheel if k.endswith("/RECORD"))
        if change == "wheel":
            wheel["startup.pth"] = b"unexpected"
        else:
            wheel[record.removesuffix("RECORD") + "entry_points.txt"] = (
                b"[ear.builtin.v1]\nsequential_records = ear_api.app\n"
            )
        del wheel[record]
        wheel[record] = earmod.wheel_record(wheel, record)
        contents[key] = earmod.archive(wheel)
    if change == "identity":
        contents["manifest.json"] = contents["manifest.json"].replace(APP.encode(), b"other_app")
    if change == "content":
        contents["web/sequential-records.js"] = b"changed"
        blob = earmod.archive(contents)
    elif change == "compression":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for k, v in contents.items():
                z.writestr(k, v)
        blob = buf.getvalue()
    else:
        blob = _pack(contents)
    with pytest.raises(ValueError):
        earmod.load(blob, _digest(blob))


def test_installation_needs_independent_approval_and_cannot_shadow_stock(tmp_path):
    root = tmp_path / "official"
    root.mkdir()
    package = tmp_path / "reader.earmod"
    package.write_bytes(build(APP))
    with pytest.raises(official_apps.InstallationError, match="not approved"):
        official_apps.manage(root, tmp_path, "install", str(package))
    pins = tmp_path / "official-apps.json"
    pins.write_text(json.dumps({APP: _digest(package.read_bytes())}))
    with pytest.raises(official_apps.InstallationError, match="already supplied"):
        official_apps.manage(root, tmp_path, "install", str(package))
    assert not list(root.iterdir())


def test_revalidation_and_failed_enable_leave_operator_state_intact(tmp_path, monkeypatch):
    root = tmp_path / "official"
    root.mkdir()
    slot = root / f"{APP}.disabled"
    blob = build(APP)
    (tmp_path / "official-apps.json").write_text(json.dumps({APP: _digest(blob)}))
    slot.write_bytes(blob)
    slot.chmod(0o600)

    def manage(action):
        return official_apps.manage(root, tmp_path, action, APP)

    assert json.loads(manage("info"))["enabled"] is False
    monkeypatch.setattr(official_apps, "_check", lambda items: None)

    def incompatible(_):
        raise ImportError("incompatible")

    monkeypatch.setattr(official_apps, "_import", incompatible)
    with pytest.raises(ImportError):
        manage("enable")
    assert slot.read_bytes() == blob and not (root / f"{APP}.enabled").exists()
    slot.write_bytes(blob + b"x")
    with pytest.raises(official_apps.InstallationError, match="not approved"):
        official_apps.activate(root, tmp_path)
    assert not official_apps.active_catalog()
    slot.write_bytes(blob)
    slot.chmod(0o644)
    with pytest.raises(official_apps.InstallationError, match="unsafe"):
        manage("uninstall")
    assert slot.exists()
    slot.chmod(0o600)
    (root / f"{APP}.enabled").symlink_to(slot)
    with pytest.raises((OSError, ValueError)):
        manage("info")
    assert Path(slot).read_bytes() == blob


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "extra",
        "wrong-app",
        "worker-id",
        "grant",
        "optional",
        "provider",
        "record",
        "version",
    ],
)
def test_worker_is_bound_to_reviewed_application_and_abi(change):
    blob = build("activity_notes")
    assert build("activity_notes") == blob
    worker = earmod.load(blob, _digest(blob)).worker
    assert worker is not None and worker.provider == "ear_extraction.portable"
    parts = _contents(blob)
    key = next(k for k in parts if k.startswith("worker/") and k.endswith(".whl"))
    manifest = json.loads(parts["worker/manifest.json"])
    if change == "missing":
        del parts[key]
    elif change == "extra":
        parts["worker/start.py"] = b"pass"
    elif change == "wrong-app":
        parts = _contents(build(APP)) | {k: v for k, v in parts.items() if k.startswith("worker/")}
    elif change in ("provider", "record"):
        wheel = _contents(parts[key])
        entry = next(k for k in wheel if k.endswith("/entry_points.txt"))
        wheel[entry] = wheel[entry].replace(b".portable", b".domain")
        record = next(k for k in wheel if k.endswith("/RECORD"))
        if change == "provider":
            del wheel[record]
            wheel[record] = earmod.wheel_record(wheel, record)
        parts[key] = earmod.archive(wheel)
    else:
        if change == "worker-id":
            manifest["metadata"]["id"] = "other"
        elif change == "version":
            manifest["metadata"]["version"] = "0.2.0"
        elif change == "optional":
            manifest["bindings"]["requires"][0]["optional"] = True
        else:
            manifest["bindings"]["requires"][0]["name"] = "storage.recording_publish"
        parts["worker/manifest.json"] = json.dumps(manifest).encode()
    modified = _pack(parts)
    with pytest.raises(ValueError):
        earmod.load(modified, _digest(modified))


def test_activity_slot_needs_unambiguous_activation_id(tmp_path):
    name = "activity_notes"
    blob = build(name)
    pins = {name: _digest(blob)}
    for suffix in ["enabled", "enabled.a", "enabled." + "f" * 32 + ".more", "disabled." + "e" * 32]:
        root = tmp_path / suffix
        root.mkdir()
        slot = root / f"{name}.{suffix}"
        slot.write_bytes(blob)
        slot.chmod(0o600)
        with pytest.raises(official_apps.InstallationError):
            official_apps._snapshot(root, pins)
