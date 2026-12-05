"""One idle click-to-usable sample, disposable single-UID backend (not C32 mapped).

EAR_RUN_IDLE_INIT_PERF=1 EAR_RUN_POSTGRES_TESTS=1 EAR_RUN_NATS_TESTS=1 \
EAR_WORKSPACE_BROWSER=1 .venv/bin/python -m pytest -qs tests/perf/test_idle_account_init.py

Repeat in separate pytest processes for independent cold-account samples. One run
does not estimate p95. Optional EAR_IDLE_INIT_MAX_MS sets a per-sample budget.
EAR_IDLE_INIT_STANDBY_DB=1 fills one anonymous DB reserve before the new account exists.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import httpx
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from modules.core.storage.tests import test_managed_account_flow as flow
from modules.core.storage.tests.conftest import postgres_server as postgres_server

pytestmark = [pytest.mark.postgres, pytest.mark.nats]


def test_idle_click_to_usable(request, monkeypatch):
    if os.getenv("EAR_RUN_IDLE_INIT_PERF") != "1":
        pytest.skip("opt-in idle click benchmark")
    assert sys.platform == "linux"
    gates = ("EAR_RUN_POSTGRES_TESTS", "EAR_RUN_NATS_TESTS", "EAR_WORKSPACE_BROWSER")
    assert all(os.getenv(k) == "1" for k in gates), "all local integration gates required"
    reject = ("EAR_POSTGRES_TEST_DSN", "EAR_NATS_TEST_DSN", "DOCKER_HOST", "DOCKER_CONTEXT")
    assert not any(os.getenv(k) for k in reject), "only disposable local services are allowed"
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.syspath_prepend(str(flow.DEPLOY))
    from managed_runtime import Runtime

    node = shutil.which("node")
    cache = Path.home() / ".cache/ms-playwright"
    candidates = sorted(
        cache.glob("chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell")
    )
    chrome = Path(
        os.getenv("EAR_CHROME")
        or (str(candidates[-1]) if candidates else shutil.which("chromium") or "")
    )
    assert node and chrome.is_absolute() and chrome.is_file() and os.access(chrome, os.X_OK)
    image = flow.local._docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine")
    assert image.returncode == 0, "load the test image locally first; no pulls"
    options = conninfo_to_dict(request.getfixturevalue("postgres_server"))
    options.pop("connect_timeout")
    dsn = SecretStr(make_conninfo("", **options))
    with tempfile.TemporaryDirectory(prefix="ear-idle-") as tmp, ExitStack() as stack:
        root = Path(tmp).resolve()
        identity = flow._dir(root / "identity") / "accounts.json"
        directory = flow.AccountDirectory(identity)
        owner = directory.bootstrap(subject="alpha").credential.get_secret_value()
        registry, resources, policy, slot = [
            flow._dir(root / name) for name in ("published", "resources", "policy", "slot")
        ]
        stack.callback(flow._remove_brokers, resources)
        services = flow.Services(stack)
        approved = tuple(map(services.base, flow.SUBJECTS))

        def app(origin):
            cfg = {
                "mode": "production",
                "managed_accounts_only": True,
                "accounts": [],
                "server": {"public_origin": origin},
                "account_directory_file": identity,
                "account_module_settings_directory": policy,
                "managed_runtime_directory": registry,
                "managed_runtime_resources_directory": resources,
                "approved_model_base_urls": approved,
            }
            return flow.create_multiuser_app(flow.MultiuserSettings.model_validate(cfg))

        origin = stack.enter_context(flow.loopback(app_for_origin=app))
        inventory = flow.provision.HostInventory(
            account_directory_file=identity,
            managed_runtime_directory=registry,
            managed_runtime_resources_directory=resources,
            policy_root=policy,
            public_origin=origin,
            postgres_admin_dsn=dsn,
            nats_image=image.stdout.strip(),
            approved_model_base_urls=approved,
            recording=flow.provision.Recording(
                adapter_version="ear-native/0.1.0+c32-fixture",
                launcher_argv=("/usr/bin/false",),
                ffmpeg_path="/usr/bin/false",
                ffprobe_path="/usr/bin/false",
            ),
        )
        http = stack.enter_context(httpx.Client(base_url=origin, trust_env=False, timeout=10))
        assert flow._call(http, owner, "POST", flow.ACCOUNT_RUNTIME, 202, json={}) == {
            "state": "pending"
        }
        flow._reconcile(inventory, directory, services, {"alpha": "ready"})
        ctrl = f"{flow.CONTROLS}/{flow.NOTES}"
        enable = {"enabled": True, "expected_revision": 1}
        flow._call(http, owner, "PUT", ctrl, json=enable)
        ui = flow.Browser(stack, root, origin, node, chrome)
        subject = flow.DYNAMIC
        use_standby = os.getenv("EAR_IDLE_INIT_STANDBY_DB") == "1"
        runtime_config = flow.provision.HostConfig(
            enabled=True, inventory=inventory, standby_database=use_standby
        )
        if use_standby:
            from standby_db import fill

            alpha_plan = flow.provision.read_document(resources / "alpha" / "plan.json")
            assert alpha_plan is not None and not alpha_plan.get("standby_database")
            fill_started = time.monotonic()
            assert fill(runtime_config) == "prepared"
            print("EAR_ANONYMOUS_DB_FILL_MS", round((time.monotonic() - fill_started) * 1000, 1))
        flow.managed_dispatch.initialize_slot(inventory, slot)
        times = {}

        class ObservedBackend(flow.local.LocalLaneBackend):
            def __call__(self, lane, check):
                if lane.plan.subject == subject:
                    assert bool(lane.plan.standby_database) == use_standby
                    times.setdefault("backend_enter", time.monotonic())
                return super().__call__(lane, check)

        runtime = Runtime(
            runtime_config,
            slot,
            backend=ObservedBackend(inventory, services=services),
        )
        idle, stop = threading.Event(), threading.Event()

        def report(value):
            if value.status == "done" and value.prerequisites.get("alpha") == "verified":
                idle.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(runtime.run, serve=True, stop=stop, report=report)
            try:
                assert idle.wait(60), "no successful idle round"
                # Establish idle BEFORE account creation, never wait for a subject-specific warmup.
                times["create_started"] = time.monotonic()
                key = ui("create", token=owner, subject=subject, peers=["alpha"])
                assert key is not None
                ui("uninitialized", token=key, subject=subject)
                assert (
                    not (resources / subject).exists()
                    and not (registry / f"{subject}.json").exists()
                )
                assert (
                    flow._call(http, key, "GET", "/v1/session", 503)["code"]
                    == "personal_lane_unavailable"
                )
                times["click"] = time.monotonic()
                ui("initialize")  # Real DOM click and 202/pending; no manual reconcile.
                times["pending_seen"] = time.monotonic()

                def ready():
                    assert not worker.done(), "runtime stopped before readiness"
                    state = flow._call(http, key, "GET", flow.ACCOUNT_RUNTIME)["state"]
                    assert state in {"pending", "ready"}, "initialization failed"
                    return state == "ready"

                flow._until("user API ready", ready, timeout=300)
                times["ready_seen"] = time.monotonic()
                ui("ready", subject=subject)  # No forced browser refresh.
                times["ui_ready"] = time.monotonic()
                flow._call(http, key, "PUT", ctrl, json=enable)
                reply = flow._call(
                    http,
                    key,
                    "POST",
                    "/v1/feedback",
                    202,
                    json={
                        "request_id": flow.new_id(),
                        "module": "extraction",
                        "command": {"kind": "extract", "interval": flow.INTERVAL},
                    },
                )
                record = f"/v1/feedback/{reply['feedback_id']}/status"
                assert flow._call(http, key, "GET", record)["status"]
                times["usable"] = time.monotonic()
                assert flow._call(http, owner, "GET", record, 404)["code"] == "not_found"
            finally:
                stop.set()
                worker.result(timeout=60)
        assert "backend_enter" in times
        elapsed = {key: round((t - times["click"]) * 1000, 1) for key, t in times.items()}
        print("EAR_IDLE_INIT_MS " + json.dumps(elapsed, sort_keys=True))
        if (limit := os.getenv("EAR_IDLE_INIT_MAX_MS")) is not None:
            assert (times["usable"] - times["click"]) * 1000 <= float(limit)
