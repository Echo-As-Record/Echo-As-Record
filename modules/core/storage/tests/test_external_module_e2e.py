"""A host-installed third-party package and worker, with isolated live Ear services."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from textwrap import dedent

import httpx
import pytest
from ear_api.app import create_app
from ear_api.config import Settings
from ear_api.module_manifests import discover_installed_modules
from ear_contracts import SemanticRecord, new_id
from ear_storage.management import FEEDBACK
from ear_storage.relay import RelayStore, run_relay
from ear_storage_client import Context, Create, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError

from .test_api_gateway_integration import headers, loopback
from .test_http_postgres import live_server
from .test_management_integration import env as env
from .test_management_integration import setup as setup

MODULE = "external_notes"
OWN_TYPE = MODULE + "_item"
VIEW = "external-notes"
ASSET = "external-notes.js"
METADATA = {
    "id": MODULE,
    "category": "application",
    "name": "External notes",
    "description": "Synthetic activity projection",
}
FRONTEND = {"view_id": VIEW, "label": "External notes", "assets": [ASSET]}
SCRIPT = (
    f"window.EarWebModules.register('{VIEW}', {{mount({{reader}}) {{ "
    "reader.textContent = 'Synthetic external notes'; }});\n"
)

# This is the third party's entire worker. It has no repo-relative imports or paths:
# the test writes it into the installed package and executes it with Python -I there.
WORKER = dedent("""\
    import json
    import os
    import sys
    from pathlib import Path

    from ear_contracts import DataChanged, SemanticRecord
    from ear_module_sdk import ModuleContext
    from ear_storage_client import Context, Create, MarkProcessed, PermissionDenied, Query

    config = json.loads(sys.stdin.readline())
    module = config["module"]
    consumer = module + ".managed"
    runtime = Path(config["runtime_directory"])
    with ModuleContext.connect(
        module,
        storage_url=config["storage_url"],
        storage_token=config["storage_token"],
        runtime_directory=runtime,
    ) as ctx:
        assert not (runtime / "ready").exists(), "connect must not report readiness"
        try:
            ctx.storage.query(Query("person"))
        except PermissionDenied:
            pass
        else:
            raise AssertionError("unapproved read was allowed")

        def handle(event):
            assert isinstance(event, DataChanged) and event.data_type == "activity"
            assert event.event_id == config["source_event_id"]
            source = ctx.storage.get(event.data_id)
            assert isinstance(source, SemanticRecord) and source.id == config["source_id"]
            ctx.storage.write(
                [
                    Create(
                        config["own_type"],
                        config["output_id"],
                        {"source_id": source.id, "text": source.payload["text"].upper()},
                    ),
                    MarkProcessed(consumer, event.event_id),
                ],
                Context.of(event),
            ).check()

        ctx.storage.subscribe(consumer, handle)
        assert ctx.storage.poll_once(consumer) == 1, "source event was not delivered"
        assert ctx.storage.is_processed(consumer, config["source_event_id"]), "no work committed"
        ctx.report_ready()
        print(json.dumps({"pid": os.getpid(), "cwd": str(Path.cwd()), "module": ctx.module_id}),
              flush=True)
        assert sys.stdin.readline() == "finish\\n"
    """)


@contextmanager
def running_worker(script: Path, config: dict):
    token = config["storage_token"]
    with subprocess.Popen(
        [sys.executable, "-I", "-B", script.name],
        cwd=script.parent,
        env={},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        assert child.stdin is not None and child.stdout is not None and child.stderr is not None
        try:
            # Keep disposable credentials off argv and the environment.
            child.stdin.write(json.dumps(config) + "\n")
            child.stdin.flush()
            assert select.select([child.stdout], [], [], 30)[0], "worker gave no readiness report"
            line = child.stdout.readline()
            if not line:
                child.wait(timeout=5)
                pytest.fail(child.stderr.read().replace(token, "<redacted>"))
            assert child.poll() is None, "worker exited before the readiness check"
            yield json.loads(line)
            child.stdin.write("finish\n")
            child.stdin.flush()
            assert child.wait(timeout=5) == 0, child.stderr.read().replace(token, "<redacted>")
        finally:
            if child.poll() is None:
                child.kill()


@pytest.fixture
def external_package(tmp_path):
    package = tmp_path.resolve() / "packages" / MODULE
    assert not package.is_relative_to(Path(__file__).resolve().parents[4])
    package.mkdir(parents=True)
    (package / "manifest.json").write_text(
        json.dumps({"api_version": 1, "metadata": METADATA, "frontend": FRONTEND}),
        encoding="utf-8",
    )
    (package / ASSET).write_text(SCRIPT, encoding="utf-8")
    return package


@pytest.mark.parametrize("field", ["types", "read_types", "subscribe_types"])
def test_external_manifest_cannot_declare_storage_authority(external_package, field):
    path = external_package / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest[field] = [{"name": OWN_TYPE, "kind": "semantic"}] if field == "types" else ["person"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(
        ValueError, match=rf"^invalid module manifest: {MODULE}(?: \([^)]*\))?$"
    ) as exc:
        discover_installed_modules(external_dir=external_package.parent)
    # No untrusted permission field/value should be echoed through diagnostics.
    assert field not in str(exc.value) and OWN_TYPE not in str(exc.value)


@pytest.mark.parametrize("version", [None, True, "1", 3])
def test_external_manifest_requires_supported_version(external_package, version):
    path = external_package / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["api_version"] = version
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(
        ValueError, match=rf"^invalid (external )?module manifest: {MODULE}(?: \(api_version\))?$"
    ):
        discover_installed_modules(external_dir=external_package.parent)


@pytest.mark.postgres
@pytest.mark.nats
def test_installed_external_module_lifecycle(setup, external_package, tmp_path):
    dsn, backend, cfg, service, operator, admin, processor = setup
    worker = operator.issue_principal("storage", read_types=[FEEDBACK], subscribe_types=[FEEDBACK])
    user = operator.issue_principal("api")
    extractor = operator.issue_principal("extraction")
    admin_token, user_token = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    runtime = tmp_path.resolve() / "runtime" / MODULE
    runtime.mkdir(parents=True)
    ready = runtime / "ready"
    script = external_package / "worker.py"
    script.write_text(WORKER, encoding="utf-8")

    def relay():
        return asyncio.run(run_relay(RelayStore(dsn, cfg), once=True))

    with live_server(service) as storage_url:
        settings = Settings.model_validate(
            {
                "storage_url": storage_url,
                "external_modules_directory": external_package.parent,
                "external_modules_runtime_directory": runtime.parent,
                "bindings": [
                    {
                        "subject": "admin",
                        "role": "admin",
                        "token": admin_token,
                        "storage_token": admin.token,
                    },
                    {
                        "subject": "user",
                        "role": "user",
                        "token": user_token,
                        "storage_token": user.token,
                    },
                ],
            }
        )
        with (
            loopback(create_app(settings)) as api_url,
            httpx.Client(base_url=api_url, trust_env=False, timeout=15) as http,
        ):
            auth = headers(admin_token)
            manage_path = "/v1/management/requests"

            def get_json(path):
                response = http.get(path, headers=auth)
                assert response.status_code == 200, response.text
                return response.json()

            def center_status(enabled, state):
                (item,) = [m for m in get_json("/v1/module-center")["modules"] if m["id"] == MODULE]
                assert item["category"] == METADATA["category"]
                assert item["name"] == METADATA["name"]
                assert item["description"] == METADATA["description"]
                assert item["external"] is True and item["installed"] is True
                assert item["has_view"] is True and item["frontend"] == FRONTEND
                assert item["manageable"] is False
                assert item["enabled"] is enabled and item["state"] == state

            def request_body(action, **fields):
                return {"request_id": new_id(), "module": MODULE, "action": action, **fields}

            def manage(body):
                submitted = http.post(manage_path, headers=auth, json=body)
                assert submitted.status_code == 202, submitted.text
                accepted = submitted.json()
                result_path = "/v1/management/results/" + accepted["result_id"]
                assert (
                    accepted["status"] == get_json(result_path)["payload"]["status"] == "accepted"
                )
                assert relay().delivered >= 1
                assert processor.poll_once(worker.token) == 1
                final = get_json(result_path)["payload"]
                assert final["status"] == "succeeded", final
                return accepted, final

            def claim(accepted):
                path = f"/v1/management/credentials/{accepted['feedback_id']}/claim"
                response = http.post(path, headers=auth, json={})
                assert response.status_code == 200, "credential claim failed"
                assert response.headers["cache-control"] == "no-store"
                assert http.post(path, headers=auth, json={}).status_code == 403
                return response.json()["token"]

            assert http.get("/v1/module-center").status_code == 401
            assert http.get("/v1/module-center", headers=headers(user_token)).status_code == 403
            center_status(None, "unknown")
            assert get_json("/v1/plugins")["items"] == []
            assert OWN_TYPE not in backend.registry

            # The same-origin view and its allowlisted asset are presentation only.
            views = http.get("/v1/web-views")
            assert views.status_code == 200
            (view,) = [m for m in views.json()["modules"] if m["id"] == MODULE]
            assert view == {"id": MODULE, "category": METADATA["category"], "frontend": FRONTEND}
            asset_root = f"/results/module-assets/{MODULE}/"
            asset = http.get(asset_root + ASSET)
            assert asset.status_code == 200 and asset.text == SCRIPT
            assert asset.headers["content-type"].split(";")[0] == "text/javascript"
            for filename in ("manifest.json", script.name):
                assert http.get(asset_root + filename).status_code == 404

            registration = request_body(
                "register_plugin",
                types=[{"name": OWN_TYPE, "kind": "semantic"}],
                read_types=["activity", OWN_TYPE],
                subscribe_types=["activity"],
            )
            assert (
                http.post(manage_path, headers=headers(user_token), json=registration).status_code
                == 403
            )
            invalid = registration | {
                "types": [registration["types"][0] | {"writer": "extraction"}]
            }
            assert http.post(manage_path, headers=auth, json=invalid).status_code == 422
            assert get_json("/v1/plugins")["items"] == [] and OWN_TYPE not in backend.registry
            assert manage(registration)[1]["enabled"] is False
            assert backend.registry.writer_of(OWN_TYPE) == MODULE
            center_status(False, "unknown")

            first = claim(manage(request_body("rotate_credentials"))[0])
            with RemoteStorageClient(first, storage_url) as old:
                with pytest.raises(AuthenticationError):
                    old.query(Query("activity"))
                assert manage(request_body("enable"))[1]["enabled"] is True
                assert old.module == MODULE
                rotated, _ = manage(request_body("rotate_credentials"))
                with pytest.raises(AuthenticationError):
                    old.query(Query("activity"))
                token = claim(rotated)
            center_status(True, "unknown")
            (plugin,) = get_json("/v1/plugins")["items"]
            assert plugin["module"] == MODULE and plugin["enabled"] is True
            assert plugin["read_types"] == ["activity", OWN_TYPE]
            assert plugin["subscribe_types"] == ["activity"]
            assert [spec["name"] for spec in plugin["types"]] == [OWN_TYPE]

            source_id, output_id = new_id(), new_id()
            with RemoteStorageClient(extractor.token, storage_url, module="extraction") as source:
                (event,) = (
                    source.write(
                        [Create("activity", source_id, {"text": "synthetic activity"})],
                        Context.system(),
                    )
                    .check()
                    .events
                )
            assert relay().delivered == 1
            with running_worker(
                script,
                {
                    "storage_url": storage_url,
                    "storage_token": token,
                    "runtime_directory": str(runtime),
                    "module": MODULE,
                    "own_type": OWN_TYPE,
                    "source_id": source_id,
                    "source_event_id": event.event_id,
                    "output_id": output_id,
                },
            ) as identity:
                assert identity["module"] == MODULE and identity["pid"] != os.getpid()
                assert identity["cwd"] == str(external_package)
                assert ready.read_bytes() == b""
                center_status(True, "running")
            with RemoteStorageClient(token, storage_url) as current:
                output = current.get(output_id)
                assert isinstance(output, SemanticRecord) and output.data_type == OWN_TYPE
                assert output.payload == {"source_id": source_id, "text": "SYNTHETIC ACTIVITY"}
                stale = time.time() - 120  # Exercise expiry without sleeping for a minute.
                os.utime(ready, (stale, stale))
                center_status(True, "unknown")

                assert manage(request_body("disable"))[1]["enabled"] is False
                center_status(False, "unknown")
                assert get_json("/v1/plugins")["items"][0]["enabled"] is False
                with pytest.raises(AuthenticationError):
                    current.get(output_id)
                denied_id = new_id()
                with pytest.raises(AuthenticationError):
                    current.write([Create(OWN_TYPE, denied_id, {})], Context.system())
                assert backend.get(denied_id) is None
                assert backend.get(output_id) == output

            # The API binding still says admin, but the Storage directory no longer authorizes it.
            operator.set_admin(admin.principal_id, admin=False)
            assert http.get("/v1/module-center", headers=auth).status_code == 403
