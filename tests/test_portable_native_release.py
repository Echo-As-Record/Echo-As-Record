"""Opt-in: extract a real trusted archive and run its own production process, twice."""

from __future__ import annotations

import ctypes
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest


def no_outbound_connect():
    """Acceptance host only: kill the launched service and descendants on connect(2).

    Incoming loopback HTTP + incoming local control packets use bind/listen/accept;
    the pytest client is outside the filter. No namespace setup or root required.
    """
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    number = lib.seccomp_syscall_resolve_name(b"connect")
    if number < 0:
        raise RuntimeError("cannot install release acceptance policy")
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError("cannot initialize release acceptance policy")
    if lib.seccomp_rule_add(ctx, 0x80000000, number, 0) or lib.seccomp_load(ctx):  # KILL_PROCESS
        raise RuntimeError("cannot enforce release acceptance policy")
    lib.seccomp_release(ctx)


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
        preexec_fn=no_outbound_connect,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as service:
        try:
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                if service.poll() is not None:
                    pytest.fail(f"release process exited unexpectedly: {service.returncode}")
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
    package.mkdir()
    with tarfile.open(name, "r:gz") as tar:
        tar.extractall(package, filter="data")
    app = package / "ear-portable/ear"
    env = {
        "HOME": str(tmp_path / "new home"),
        "XDG_CONFIG_HOME": str(tmp_path / "configuration"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
        "PATH": "",
        "PYTHONPATH": "/missing",
        "PYTHONHOME": "/missing",
        "EAR_API_DEVICE_SOCKET_CONFIG": "/must-not-inherit",
    }
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    owner_path = tmp_path / "state/ear-portable/handoff/owner.json"
    with production_process(app, env, port, tmp_path) as service:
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
        member = None
        accounts_path = "/v1/settings/accounts"
        if chrome:
            browser = Path(__file__).resolve().parents[1] / "deploy/portable/accept_browser.py"
            with owner_path.open("rb") as handoff:
                check = subprocess.run(
                    [
                        sys.executable,
                        str(browser),
                        "--port",
                        str(port),
                        "--chrome",
                        chrome,
                        "--expect",
                        "directory-only",
                        "--create-disposable-account",
                    ],
                    stdin=handoff,
                    cwd=tmp_path,
                    timeout=220,
                )
            if check.returncode:
                pytest.fail(f"browser acceptance failed; service exit status: {service.poll()}")
        else:
            status, body = request(port, accounts_path, bearer=owner, payload={"subject": "member"})
            assert status == 201
            member = json.loads(body)["credential"]
            assert (
                request(port, "/v1/settings/account-runtime", bearer=member, payload={})[0] == 404
            )
            assert request(port, "/v1/session", bearer=member)[0] == 503
            assert request(port, accounts_path, bearer=member)[0] == 403

        def subjects():
            code, result = request(port, accounts_path, bearer=owner)
            assert code == 200
            return {row["subject"] for row in json.loads(result)["accounts"]}

        before = subjects()
        assert "owner" in before and len(before) == 2
        assert (
            subprocess.check_output([app, "status"], env=env, cwd=tmp_path).strip() == b"listening"
        )
        duplicate = subprocess.run(
            [app, "--port", str(port)], env=env, cwd=tmp_path, timeout=10, capture_output=True
        )
        assert duplicate.returncode != 0
        assert (
            subprocess.check_output([app, "stop"], env=env, cwd=tmp_path, timeout=50).strip()
            == b"stopped"
        )
        assert service.wait(5) == 0
        log = service.communicate()[0]
        safe_log = all(token.encode() not in log for token in (owner, member) if token)
        assert safe_log, "credential appeared in service output"
    with production_process(app, env, port, tmp_path) as service:
        assert owner_digest == hashlib.sha256(owner_path.read_bytes()).digest()
        assert subjects() == before
        if member:
            assert json.loads(request(port, "/v1/me", bearer=member)[1]) == {
                "subject": "member",
                "role": "user",
            }
        subprocess.run([app, "stop"], env=env, cwd=tmp_path, check=True, timeout=50)
        assert service.wait(5) == 0
