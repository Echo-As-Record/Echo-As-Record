"""A stock-free interpreter per boot, real sealed wheels, one continuous synthetic store."""

import hashlib
import json
import os
import runpy
import subprocess
import sys
from datetime import datetime
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from zipimport import zipimporter

APP = "activity_notes"
TOOL = "activity"
ROOT = Path(__file__).resolve().parents[1]
CONTROLS = "/v1/settings/module-controls/"
INTERVAL = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:15:00Z"}


def _child():
    bundle = Path.cwd()
    sys.path[:0] = [
        str(bundle / "site"),
        str(ROOT / "deploy"),
        str(ROOT / "deploy/account-runtime"),
    ]
    from ear_api import official_apps
    from ear_api.account_module_controls import AccountModuleControls
    from ear_api.app import create_app
    from ear_api.config import Settings
    from ear_api.managed_extensions import load_managed_catalog
    from fastapi.testclient import TestClient

    configure = import_module("portable.modules").configure

    assert not find_spec("ear_activity_notes") and not find_spec("ear_extraction")
    registry = bundle / "registry"
    phase, *args = sys.argv[1:]
    if phase == "manage":
        for action in args:
            official_apps.manage(
                registry,
                bundle,
                action,
                str(bundle / "notes.earmod") if action == "install" else APP,
            )
        return
    fixture = json.load(sys.stdin)
    official_apps.activate(registry, bundle)
    assert not find_spec("ear_extraction")
    authorized = phase in {"confirm", "restart", "reactivate", "reinstall"}
    grant = {
        "options": {"recording_profile": "local-" + "1" * 64},
        "accept_new": True,
        "services": {"storage.transcript_extraction": 1, "model.generate": 1},
    }
    if phase == "partial":
        del grant["services"]["model.generate"]
    (bundle / "module-grants.json").write_text(
        json.dumps({"version": 2, "modules": {} if phase == "reader" else {TOOL: grant}})
    )
    backend = SimpleNamespace(authorize=lambda item: True)
    runtime = bundle / phase
    runtime.mkdir(exist_ok=True, mode=0o700)
    if phase == "invalid":
        # An explicit site policy supersedes a valid default release grant.
        site = runtime / "module-runtime.json"
        site.write_text(json.dumps({"version": 2, "modules": {TOOL: {**grant, "options": {}}}}))
        site.chmod(0o600)
    _, plan = configure(backend, runtime, bundle=bundle)
    assert [i.identifier for i in plan] == ([TOOL] if authorized else [])
    catalog = load_managed_catalog(None, (), workers=[i.identifier for i in plan])
    assert (APP in catalog) == (phase != "absent")
    assert (TOOL in catalog) == authorized
    assert bool(find_spec("ear_extraction")) == (authorized or phase == "invalid")
    if authorized:
        adapter = plan[0].adapter
        assert isinstance(adapter.__loader__, zipimporter)
        assert adapter.__loader__.archive.startswith("/proc/self/fd/")
        assert adapter.run(SimpleNamespace(request_id=None, stopping=lambda: False)) == "idle"
        if phase == "confirm":
            from ear_storage.core_deployment import core_mvp_registry

            # Reuse the worker's synthetic two-account scenario, but resolve every
            # extraction import from the sealed package (no demo module shipped).
            source = ROOT / "modules/applications/activity_notes/activity/tests"
            scenario = runpy.run_path(str(source / "test_portable_activity.py"))
            assert scenario["run"] is adapter.run
            scenario["exercise_account_gateway"](bundle, registry=core_mvp_registry())
    policy_root = bundle / "controls"
    controls = AccountModuleControls(policy_root, "owner", catalog)
    app = create_app(
        Settings.model_validate(fixture["settings"]),
        account_controls=controls,
        installed_catalog=catalog,
        production_multiuser=True,
    )
    with TestClient(
        app, headers={"Authorization": "Bearer " + fixture["settings"]["bindings"][0]["token"]}
    ) as web:
        if phase == "reader":
            assert (
                web.put(CONTROLS + APP, json={"enabled": True, "expected_revision": 1}).status_code
                == 200
            )
        visible = phase not in {"absent", "disabled"}
        old = web.get("/v1/timeline")
        new = web.get("/v1/apps/activity_notes/timeline")
        assert old.status_code == new.status_code == (200 if visible else 404)
        if visible:
            assert old.json() == new.json() and old.json()["items"][0]["id"] == fixture["activity"]
            notes = web.get("/v1/apps/activity_notes/records/artifact").json()["items"]
            assert [r["payload"]["body_md"] for r in notes] == ["synthetic note"]
            detail = web.get(
                "/v1/apps/activity_notes/records/activity/" + fixture["activity"] + "?version=1"
            )
            assert detail.json()["payload"]["title_md"] == "original"
        shared = web.get(
            "/v1/records/activity/" + fixture["activity"] + "/history?after_version=0&limit=10"
        )
        assert [r["payload"]["title_md"] for r in shared.json()["items"]] == ["original", "edited"]
        feedback = {
            "request_id": fixture["request_id"],
            "module": "extraction",
            "command": {"kind": "extract", "interval": INTERVAL},
        }
        if not authorized:
            assert web.post("/v1/feedback", json=feedback).status_code == 404
            assert web.get(CONTROLS + TOOL).status_code == 404
            return
        if phase == "confirm":
            values = {
                "allow_model_calls": True,
                "window_start": INTERVAL["start"],
                "window_end": INTERVAL["end"],
            }
            result = web.put(
                CONTROLS + TOOL, json={"enabled": True, "expected_revision": 2, "values": values}
            )
            assert result.status_code == 200
            assert web.post("/v1/feedback", json=feedback).status_code == 202
        row = web.get(CONTROLS + TOOL).json()
        assert (
            row["switch_owner"] == APP
            and row["revision"] == 3
            and row["manual_task"]["interval"] == INTERVAL
        )
        bound = controls.bind_for_task(TOOL)()
        assert bound is not None
        fid = controls.confirmed_request(TOOL, bound)
        if phase in {"confirm", "restart"}:
            assert fid and fid == row["manual_task"]["feedback_id"]
            assert web.post("/v1/feedback", json=feedback).json()["feedback_id"] == fid
        else:
            assert fid is None and "request_id" not in row["manual_task"]
            assert web.post("/v1/feedback", json=feedback).status_code == 409
            if phase == "reinstall":
                body = {
                    "request_id": fixture["new_id"],
                    "confirm": True,
                    "expected_revision": 3,
                    "global_revision": 1,
                    "interval": INTERVAL,
                }
                reply = web.post(CONTROLS + TOOL + "/actions/submit", json=body)
                assert reply.status_code == 202
                assert controls.confirmed_request(TOOL, bound) == reply.json()["feedback_id"]


def test_standalone_activity_with_and_without_execution_grants(tmp_path):
    import pytest
    from ear_contracts import new_id
    from ear_storage_client import Context, Create, Update

    from modules.core.api.tests.conftest import STORAGE_USER, USER, FakeStorage, tcp_server
    from tests.test_earmod_history import _small_host
    from tools.build_earmod import build

    if not hasattr(os, "memfd_create"):
        pytest.skip("requires Linux memfd")
    _small_host(tmp_path / "site")
    registry = tmp_path / "registry"
    registry.mkdir(mode=0o700)
    (tmp_path / "controls").mkdir(mode=0o700)
    archive = build(APP)
    (tmp_path / "notes.earmod").write_bytes(archive)
    (tmp_path / "official-apps.json").write_text(
        json.dumps({APP: hashlib.sha256(archive).hexdigest()})
    )
    store = FakeStorage()
    writer = store.storage.client("extraction")
    activity = new_id()
    start = datetime.fromisoformat(INTERVAL["start"])
    end = datetime.fromisoformat(INTERVAL["end"])
    writer.write(
        [
            Create(
                "activity", activity, {"title_md": "original"}, event_start=start, event_end=end
            ),
            Create(
                "artifact",
                new_id(),
                {"activity_id": activity, "body_md": "synthetic note"},
                event_start=start,
                event_end=end,
            ),
        ],
        Context.system(),
    ).check()
    writer.write(
        [Update("activity", activity, 1, {"title_md": "edited"})], Context.system()
    ).check()
    with tcp_server(store.app) as url:
        fixture = {
            "settings": {
                "storage_url": url,
                "public_origin": "http://testserver",
                "bindings": [
                    {
                        "subject": "owner",
                        "role": "user",
                        "token": USER,
                        "storage_token": STORAGE_USER,
                    }
                ],
            },
            "activity": activity,
            "request_id": new_id(),
            "new_id": new_id(),
        }

        def run(*args):
            subprocess.run(
                [sys.executable, "-IBS", Path(__file__).resolve(), *args],
                cwd=tmp_path,
                env={"PATH": "", "HOME": str(tmp_path)},
                check=True,
                input=json.dumps(fixture),
                text=True,
                timeout=45,
            )

        run("absent")
        run("manage", "install")
        run("disabled")
        run("manage", "enable")
        run("reader")
        run("partial")
        run("invalid")
        assert not store.receipts
        run("confirm")
        first = tuple(registry.iterdir())
        run("manage", "enable")
        assert tuple(registry.iterdir()) == first
        run("restart")
        ledger = tmp_path / "controls/manual.account-owner.json"
        saved = ledger.read_bytes()
        run("manage", "disable")
        run("disabled")
        run("manage", "enable")
        assert tuple(registry.iterdir()) != first
        run("reactivate")
        run("manage", "uninstall")
        run("absent")
        assert saved == ledger.read_bytes() and len(store.receipts) == 1
        run("manage", "install", "enable")
        run("reinstall")
        assert len(store.receipts) == 2


if __name__ == "__main__":
    _child()
