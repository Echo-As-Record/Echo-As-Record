"""Exercise the fresh-host reconciliation policy via actual managed HTTP and worker UDS.

Only the rootless OCI executor is replaced by a local subprocess executor. Real SDK,
private files and account admission; no daemon, external peer, firewall or live accounts.
"""

import importlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from ear_api.device_module import PATH
from fastapi.testclient import TestClient
from pydantic import SecretStr

from .test_external_https_origin import PUBLIC, enable_external
from .test_managed_accounts_http import private
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import auth


def _json(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return str(path)


def test_fresh_module_controls_real_worker_without_api_restart(tmp_path, fresh_env, monkeypatch):
    pytest.importorskip("earlink")
    pytest.importorskip("iroh")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "deploy/fresh-host"))
    tick = importlib.import_module("device_runtime").reconcile_once
    enable_external(fresh_env)
    admin = SecretStr(fresh_env.admin)
    directory = fresh_env.directory
    assert directory.request_initialization(admin) == "pending"
    assert directory.finish_initialization("operator", ready=True)
    module = private(tmp_path / "module")
    monkeypatch.setenv("EAR_API_DEVICE_MODULE_DIR", str(module))
    options = _json(
        tmp_path / "config.json",
        {
            "bind": "127.0.0.1:0",
            "state_dir": str(private(tmp_path / "state")),
            "materials_root": str(private(tmp_path / "inboxes")),
            "audio_target": "speech",
        },
    )
    with tempfile.TemporaryDirectory(prefix="ear-module-rpc-") as rpc:
        endpoint = {"socket_path": str(Path(rpc) / "worker.sock"), "bearer": "a" * 43}
        monkeypatch.setenv(
            "EAR_API_DEVICE_SOCKET_CONFIG", _json(tmp_path / "socket.json", endpoint)
        )
        config = _json(
            tmp_path / "worker.json",
            {
                **endpoint,
                "origin": PUBLIC,
                "directory_file": str(fresh_env.config["account_directory_file"]),
                "exchange_config": options,
            },
        )
        headers = auth(fresh_env.admin) | {"Origin": PUBLIC}
        with TestClient(fresh_env.app(), base_url=PUBLIC) as api:

            class Control:
                def read(self):
                    v = api.get(PATH, headers=headers).json()
                    return {"revision": v["revision"], "enabled": v["enabled"]}, v["observed"]

                def ack(self, desired):
                    assert self.read()[0] == desired
                    _json(module / "observed.json", desired)

            class Process:
                revision = None
                child = None

                def running(self):
                    return self.child is not None and self.child.poll() is None

                def start(self):
                    assert not self.running()
                    self.child = subprocess.Popen(
                        [sys.executable, "-IB", "-m", "ear_device_exchange.worker", config],
                        stdin=subprocess.DEVNULL,
                    )

                def stop(self):
                    if self.child and self.running():
                        self.child.terminate()
                        try:
                            self.child.wait(timeout=12)
                        except subprocess.TimeoutExpired:
                            self.child.kill()
                            self.child.wait(timeout=5)
                            raise
                        assert self.child.returncode == 0
                    self.child = None

                def ready(self):
                    result = api.post("/v1/admin/device-exchange/check", headers=headers, json={})
                    return result.status_code == 200 and result.json()["service"] == "running"

            control, process = Control(), Process()

            def request_and_wait(action):
                current, _ = control.read()
                response = api.put(
                    PATH, headers=headers, json={"revision": current["revision"], "action": action}
                )
                response.raise_for_status()
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    tick(control, process)
                    desired, observed = control.read()
                    if desired == observed:
                        return
                    time.sleep(0.05)
                pytest.fail("host did not acknowledge requested state")

            try:
                request_and_wait("enable")
                assert process.child is not None
                pid = process.child.pid
                invitation = api.post("/v1/devices/invitations", headers=headers)
                assert invitation.status_code == 201 and invitation.json()["qr"]
                request_and_wait("restart")
                assert process.child is not None and process.child.pid != pid and process.ready()
                request_and_wait("disable")
                assert not process.running() and not Path(endpoint["socket_path"]).exists()
                assert api.get("/v1/me", headers=headers).status_code == 200
            finally:
                process.stop()
