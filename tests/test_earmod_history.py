"""A real standalone wheel, no bundled apps, one synthetic Storage across host restarts."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
from importlib.util import find_spec
from pathlib import Path
from zipimport import zipimporter

APP = "sequential_records"
NAMESPACE = "ear_" + APP
ROOT = Path(__file__).resolve().parents[1]
EDIT = "独立应用中的合成修订"


def _small_host(site: Path) -> None:
    # -I -S skips editable .pth files. Stage only third-party dependencies and
    # the base host packages; no stock wheel metadata, workspace views or mocks
    # of package discovery. Copy the API outside the checkout's source layout.
    site.mkdir()
    for file in Path(sysconfig.get_path("purelib")).iterdir():
        if not file.name.startswith(("ear_", "geo_adapter")) and file.suffix != ".pth":
            (site / file.name).symlink_to(file)
    for name in (
        "ear_contract_primitives",
        "ear_contracts",
        "ear_llm_gateway",
        "ear_location_contracts",
        "ear_recording_contracts",
        "ear_materials",
        "ear_module_sdk",
        "ear_storage",
        "ear_storage_client",
    ):
        spec = find_spec(name)
        assert spec and spec.origin
        (site / name).symlink_to(Path(spec.origin).parent)
    shutil.copytree(
        ROOT / "modules/core/api/src/ear_api",
        site / "ear_api",
        ignore=shutil.ignore_patterns("__pycache__", "web_modules", "installed_modules"),
    )


def _check_web(phase, fixture, enabled):
    from ear_api.app import create_app
    from ear_api.config import Settings
    from fastapi.testclient import TestClient

    config = Settings.model_validate(fixture["settings"])
    headers = {"Authorization": "Bearer " + fixture["settings"]["bindings"][0]["token"]}
    row = fixture["row"]
    path = f"/v1/records/transcript_segment/{row['id']}"
    timeline = "/v1/apps/sequential_records/source-timeline"
    legacy = "/v1/source-timeline"
    window = {"start": row["event_start"], "end": row["event_end"], "kind": row["data_type"]}
    with TestClient(create_app(config)) as web:
        views = web.get("/v1/web-views").json()["modules"]
        assert [m["id"] for m in views] == ([APP] if enabled else [])
        asset = web.get("/results/module-assets/sequential_records/sequential-records.js")
        assert asset.status_code == (200 if enabled else 404)
        if enabled:
            assert hashlib.sha256(asset.content).hexdigest() == fixture["asset"]
            assert web.get(timeline).status_code == 401
            edit = {"expected_version": 1, "text": EDIT}
            if phase == "first":
                original = web.get(legacy, params=window, headers=headers).json()["items"]
                assert [r["text"] for r in original] == [row["payload"]["text"]]
                assert web.patch(path + "/text", headers=headers, json=edit).status_code == 200
            else:
                stale = web.patch(path + "/text", headers=headers, json=edit | {"text": "旧草稿"})
                assert stale.status_code == 409
            for url in (legacy, timeline):
                (entry,) = web.get(url, params=window, headers=headers).json()["items"]
                assert entry["id"] == row["id"] and entry["text"] == EDIT
                projection = web.get(url, params=window | {"view": "records"}, headers=headers)
                (entry,) = projection.json()["items"]
                assert EDIT in entry["display_text"] and "payload" not in entry
        else:
            for url in (legacy, timeline):
                assert web.get(url, params=window, headers=headers).status_code == 404

        # These authorized core record routes do not depend on application availability.
        expected = [(1, row["payload"]["text"])]
        if phase != "disabled":
            expected.append((2, EDIT))
        current = web.get(path, headers=headers).json()
        assert (current["version"], current["payload"]["text"]) == expected[-1]
        versions = web.get(path + "/history?after_version=0&limit=10", headers=headers).json()
        assert [(r["version"], r["payload"]["text"]) for r in versions["items"]] == expected


def _child():
    bundle = Path.cwd()
    root = bundle / "modules"
    sys.path.insert(0, str(bundle / "site"))
    from ear_api import official_apps
    from ear_api.module_manifests import discover_installed_modules

    assert not find_spec(NAMESPACE) and not discover_installed_modules()
    action, *args = sys.argv[1:]
    if action == "manage":
        for op in args:
            target = str(bundle / "reader.earmod") if op == "install" else APP
            official_apps.manage(root, bundle, op, target)
        return
    official_apps.activate(root, bundle)
    enabled = action in {"first", "restored"}
    provider = official_apps.active_provider(APP)
    assert (APP in discover_installed_modules()) == (action != "removed")
    if enabled:
        assert provider is not None and isinstance(provider.__loader__, zipimporter)
        assert provider.__loader__.archive.startswith("/proc/self/fd/")
    else:
        assert provider is None and find_spec(NAMESPACE) is None
    _check_web(action, json.load(sys.stdin), enabled)


def test_standalone_reader_preserves_transcript_history(tmp_path):
    import pytest
    from ear_contracts.sequential import NewSequentialRecord
    from ear_storage_client import AppendRaw, Context

    from modules.core.api.tests.conftest import STORAGE_USER, USER, FakeStorage, tcp_server
    from tools.build_earmod import build

    if not hasattr(os, "memfd_create"):
        pytest.skip("native applications require Linux memfd")
    _small_host(tmp_path / "site")
    (tmp_path / "modules").mkdir(mode=0o700)
    archive = build(APP)
    (tmp_path / "reader.earmod").write_bytes(archive)
    (tmp_path / "official-apps.json").write_text(
        json.dumps({APP: hashlib.sha256(archive).hexdigest()})
    )
    asset = ROOT / "modules/applications/sequential_records/web/sequential-records.js"
    example = ROOT / "contracts/records/examples/sequential-record.transcript-segment.valid.json"
    row = json.loads(example.read_bytes())
    del row["ingested_at"], row["version"]
    store = FakeStorage()
    record = NewSequentialRecord.model_validate(row)
    store.storage.client("adapter").write([AppendRaw(record)], Context.system()).check()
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
            "row": row,
            "asset": hashlib.sha256(asset.read_bytes()).hexdigest(),
        }

        def run(*args):
            subprocess.run(
                [sys.executable, "-IBS", Path(__file__).resolve(), *args],
                input=json.dumps(fixture),
                text=True,
                cwd=tmp_path,
                check=True,
                timeout=40,
                env={"HOME": str(tmp_path), "PATH": ""},
            )

        run("manage", "install")
        run("disabled")
        run("manage", "enable")
        run("first")
        run("manage", "uninstall")
        run("removed")
        run("manage", "install", "enable")
        run("restored")


if __name__ == "__main__":
    _child()
