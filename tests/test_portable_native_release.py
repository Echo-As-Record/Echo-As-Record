"""Opt-in: extract a real trusted archive and run its own production process, twice."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import pty
import re
import runpy
import socket
import subprocess
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


def request(port, path, *, bearer=None, payload=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        headers = {"Origin": f"http://127.0.0.1:{port}"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        if payload is not None:
            headers["Content-Type"] = "application/json"
        conn.request(
            "GET" if payload is None else "POST",
            path,
            body=None if payload is None else json.dumps(payload),
            headers=headers,
        )
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


@contextmanager
def production_process(command, env, port, cwd):
    with subprocess.Popen(
        [command, "run", "--port", str(port)],
        cwd=cwd,
        env=env,
        # Offline network isolation is checked by the separate loopback-only probe.
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as service:
        try:
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                if service.poll() is not None:
                    diagnostics = service.communicate()[0]
                    stage = re.search(
                        rb"portable run failed \([a-zA-Z]+ at [a-zA-Z_]+\.py:[0-9]+\)", diagnostics
                    )
                    safe = stage[0].decode() if stage else "unknown startup stage"
                    pytest.fail(
                        f"release process exited unexpectedly: {service.returncode} ({safe})"
                    )
                try:
                    if request(port, "/health/live")[0] == 200:
                        break
                except OSError:
                    pass
                time.sleep(0.05)
            else:
                pytest.fail("release listener did not become available")
            yield service
        finally:
            # Only the Popen child of this test, never a PID file or port owner.
            if service.poll() is None:
                service.terminate()
                try:
                    service.wait(6)
                except subprocess.TimeoutExpired:
                    service.kill()


def test_real_relocated_archive_is_private_offline_and_restartable(tmp_path):
    name = os.environ.get("EAR_PORTABLE_NATIVE_ARCHIVE")
    if not name:
        pytest.skip("supply a real built native archive; no fake release is substituted")
    package = tmp_path / "moved release (non-ascii 测试)"
    package.mkdir(mode=0o700)
    # data_filter deliberately clears directory modes. Restore the caller's
    # umask after creating a private release, even on group-sharing desktops.
    previous = os.umask(0o077)
    try:
        with tarfile.open(name, "r:gz") as tar:
            tar.extractall(package, filter="data")
    finally:
        os.umask(previous)
    app = package / "ear-portable/ear"
    env = {
        "HOME": str(tmp_path / "new home"),
        "XDG_CONFIG_HOME": str(tmp_path / "configuration"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / ("private release data " * 6)),
        "PATH": "",
        "PYTHONPATH": "/missing",
        "PYTHONHOME": "/missing",
        "EAR_API_EXTERNAL_HTTPS_ORIGIN": "https://ear.example.test",
        "EAR_API_DEVICE_SOCKET_CONFIG": "/must-not-inherit",
    }
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    owner_path = tmp_path / "state/ear-portable/handoff/owner.json"
    settings = tmp_path / "site.toml"
    settings.write_text(f"[server]\nport = {port}\n")
    settings.chmod(0o600)

    def cli(*args, check=True):
        return subprocess.run(
            [app, *args, "--config", settings],
            env=env,
            cwd=tmp_path,
            check=check,
            capture_output=True,
            timeout=100,
        )

    assert cli("status", check=False).returncode == 3
    assert not owner_path.exists()
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", port))
        occupied.listen()
        assert cli("start", check=False).returncode != 0
        assert not owner_path.exists()
    # Give the launcher a controlling terminal. Close it before the first request.
    pid, terminal = pty.fork()
    if pid == 0:
        os.execve(app, [app, "start", "--config", settings], env)
    try:
        try:
            assert os.waitpid(pid, 0)[1] == 0
        finally:
            os.close(terminal)
        assert request(port, "/health/live")[0] == 200
        assert cli("start", check=False).returncode != 0
        with socket.socket() as conflict:
            conflict.bind(("127.0.0.1", 0))
            conflict.listen()
            new_port = conflict.getsockname()[1]
            assert cli("restart", "--port", str(new_port), check=False).returncode != 0
        assert cli("restart", "--external-origin", "http://bad", check=False).returncode != 0
        assert request(port, "/v1/me")[0] == 401
        assert request(port, "/results/")[0] == 200
        assert request(port, "/results/results-settings.js")[0] == 200
        owner_digest = hashlib.sha256(owner_path.read_bytes()).digest()
        assert owner_path.stat().st_mode & 0o777 == 0o600
        owner = json.loads(owner_path.read_bytes())["credential"]
        assert json.loads(request(port, "/v1/me", bearer=owner)[1]) == {
            "subject": "owner",
            "role": "admin",
        }
        chrome = os.environ.get("EAR_PORTABLE_CHROME")
        accounts_path = "/v1/settings/accounts"
        if not chrome:
            pytest.fail("real Chromium is required for account creation and initialization")
        browser = runpy.run_path(str(Path(__file__).with_name("portable_browser_acceptance.py")))
        users = browser["exercise"](chrome, port, owner_path)

        def subjects():
            code, result = request(port, accounts_path, bearer=owner)
            assert code == 200
            return {row["subject"] for row in json.loads(result)["accounts"]}

        browser["verify_ingress"](port, users[0], enabled=False)
        before = subjects()
        assert "owner" in before and len(before) == 3
        snapshot = json.loads(cli("status", "--json").stdout)
        assert snapshot["status"] == "running" and snapshot["port"] == port
        assert all(snapshot[k] for k in ("web", "postgresql", "provisioner"))
        assert snapshot["accounts"]["ready"] == 2
        assert cli("run", check=False).returncode != 0
        port = new_port
        settings.write_text(f'[server]\nport = {port}\nexternal_origin = "{browser["SITE"]}"\n')
        cli("restart")
        assert subjects() == before
        browser["verify"](port, users)
        browser["verify_ingress"](port, users[0], enabled=True)
        browser["login_ready"](chrome, port, users[0])
    finally:
        assert cli("stop").stdout.strip() == b"stopped"
    assert cli("stop").stdout.strip() == b"stopped"
    assert cli("status", check=False).returncode == 3
    log = cli("logs").stdout
    assert b"service failed" in log and log.count(b"shutdown complete") == 2
    safe_log = all(token.encode() not in log for token in (owner, *(u.credential for u in users)))
    assert safe_log, "credential appeared in service output"
    env["EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN"] = browser["SITE"]
    with production_process(app, env, port, tmp_path) as service:
        assert owner_digest == hashlib.sha256(owner_path.read_bytes()).digest()
        assert subjects() == before
        browser["verify"](port, users)
        browser["verify_ingress"](port, users[0], enabled=True)
        browser["login_ready"](chrome, port, users[0])
        subprocess.run([app, "stop"], env=env, cwd=tmp_path, check=True, timeout=50)
        assert service.wait(5) == 0
