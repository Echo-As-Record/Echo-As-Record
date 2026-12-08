"""Mock HTTP/lifecycle harness with real stock feedback writes to MemoryStorage.

Exercises the acceptance client, not enrollment, live two-user readiness or a VM.
"""

import importlib.util
import json
import os
import socket
import tempfile
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import UnixStreamServer
from threading import Thread
from types import SimpleNamespace
from typing import cast

import pytest
from ear_api.business import submit_feedback
from ear_api.config import Binding
from ear_api.models import FeedbackInput
from ear_storage_client import MemoryStorage
from ear_storage_client.remote import RemoteStorageClient

spec = importlib.util.spec_from_file_location(
    "accept_accounts", Path(__file__).with_name("accept_accounts.py")
)
assert spec is not None and spec.loader is not None
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
OWNER = "S" * 43


class ScriptedSite:
    def __init__(self, fault=None):
        self.fault = fault
        self.accounts = {OWNER: self.account("owner", "admin")}
        self.runtime = {}
        self.dbs = {}
        self.polls = {}
        self.writes = []
        self.reads = []
        self.request_ids = []

    @staticmethod
    def account(subject, role):
        return dict(subject=subject, role=role, state="active", revision=1)

    def __call__(self, method, route, token, data=None):
        account = self.accounts[token]
        subject = account["subject"]
        if route == "/v1/me":
            return 200, {"subject": subject, "role": account["role"]}
        if route == m.ACCOUNTS:
            assert token == OWNER
            if method == "GET":
                rows = list(self.accounts.values())
                if self.fault == "occupied":
                    rows += [self.account("preexisting", "user")]
                return 200, {
                    "accounts": rows,
                    **({"purge_enabled": True} if self.fault == "purge-enabled" else {}),
                }
            assert method == "POST" and data is not None and data["role"] == "user"
            key = str(len(self.accounts)) * 43
            new = self.account(data["subject"], data["role"])
            self.accounts[key] = new
            self.dbs[key] = MemoryStorage().client("api")
            self.runtime[key] = "uninitialized"
            return 201, {"account": new, "credential": key}
        assert token != OWNER
        if route == m.RUNTIME:
            if method == "POST":
                assert data == {} and self.runtime[token] == "uninitialized"
                self.runtime[token] = "pending"
                return 202, {"state": "ready" if self.fault == "skips-pending" else "pending"}
            if self.runtime[token] == "pending":
                self.polls[token] = self.polls.get(token, 0) + 1
                if self.fault == "blocked":
                    return 200, {"state": "blocked"}
                if self.polls[token] > 1 and self.fault != "timeout":
                    self.runtime[token] = "ready"
            return 200, {"state": self.runtime[token]}
        assert self.runtime[token] == "ready"
        if method == "POST" and route == "/v1/feedback":
            assert data is not None
            self.writes.append(subject)
            assert data["command"]["rule"]["enabled"] is False
            self.request_ids.append(data["request_id"])

            # RemoteStorageClient adds an HTTP idempotency argument; the local
            # memory client accepts the same operations/context, no HTTP wrapper.
            def write(ops, ctx, *, request_id):
                assert request_id == ops[0].record.id
                return self.dbs[token].write(ops, ctx)

            answer = submit_feedback(
                cast(RemoteStorageClient, SimpleNamespace(write=write)),
                cast(Binding, SimpleNamespace(subject=subject)),
                FeedbackInput.model_validate(data),
            )
            if self.fault == "transport-leak":
                raise RuntimeError(OWNER)
            return 202, answer
        if method == "GET" and route.startswith("/v1/records/feedback/"):
            self.reads.append((subject, route))
            fid = route.split("/")[-1]
            record = self.dbs[token].get(fid)
            if self.fault == "cross-read" and record is None:
                return 200, {"marker": "unexpected"}
            if self.fault == "empty-marker" and record is not None:
                return 200, {"id": fid, "data_type": "feedback"}
            return (200, record.model_dump(mode="json")) if record else (404, {"code": "not_found"})
        if method == "PUT" and route.endswith("/role"):
            assert route != f"{m.ACCOUNTS}/{subject}/role" and data == {
                "expected_revision": 1,
                "role": "user",
            }
            return (
                (409, {"code": "revision_conflict"})
                if self.fault == "wrong-denial"
                else (403, {"code": "admin_required"})
            )
        pytest.fail("unapproved route")


def run(site):
    now = [0]
    return m.check_accounts(
        site,
        OWNER,
        timeout=5,
        clock=lambda: now[0],
        pause=lambda dt: now.__setitem__(0, now[0] + dt),
    )


def test_synthetic_feedback_writes_and_cross_isolation_acceptance():
    site = ScriptedSite()
    result = run(site)
    assert result == {
        "stage": "two-account-acceptance",
        "ready_accounts": 2,
        "own_feedback_readbacks": 2,
        "foreign_feedback_not_found": 2,
        "foreign_account_writes_forbidden": 2,
        "processing_requested": False,
    }
    assert len(set(site.writes)) == 2 and len(set(site.request_ids)) == 1 and len(site.reads) == 4
    assert all(key not in json.dumps(result) for key in site.accounts)


@pytest.mark.parametrize(
    "fault",
    [
        "occupied",
        "purge-enabled",
        "skips-pending",
        "blocked",
        "timeout",
        "empty-marker",
        "cross-read",
        "wrong-denial",
        "transport-leak",
    ],
)
def test_acceptance_fails_closed_without_secret_diagnostics_or_mutating_retries(fault):
    site = ScriptedSite(fault)
    with pytest.raises(m.Refused) as error:
        run(site)
    assert all(key not in str(error.value) for key in site.accounts)
    assert len(site.writes) == len(set(site.writes))
    if fault in {"purge-enabled", "occupied", "skips-pending", "blocked", "timeout"}:
        assert not site.writes
    if fault in {"occupied", "purge-enabled"}:
        assert len(site.accounts) == 1


def test_untrusted_local_listener_gets_no_http_bytes(monkeypatch):
    monkeypatch.setattr(m, "UID", os.getuid())
    with tempfile.TemporaryDirectory(dir="/tmp") as d, socket.socket(socket.AF_UNIX) as listener:
        path = Path(d) / "web.sock"
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen(1)
        with pytest.raises(m.Refused, match="system listener"):
            m.PrivateWeb(path)("GET", "/v1/me", OWNER)
        conn, _ = listener.accept()
        with conn:
            assert conn.recv(1) == b""


def test_local_http_serialization_does_not_follow_redirect(monkeypatch):
    monkeypatch.setattr(m, "UID", os.getuid())
    # Only substitute PID1 credential proof; actual Unix socket and HTTP bytes.
    monkeypatch.setattr(m, "systemd_peer", lambda sock: True)
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(
                (self.path, self.headers, self.rfile.read(int(self.headers["content-length"])))
            )
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:1/never")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            pass

    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        path = Path(d) / "web.sock"
        with UnixStreamServer(str(path), Handler) as srv:
            path.chmod(0o600)
            thread = Thread(target=srv.handle_request, daemon=True)
            thread.start()
            assert m.PrivateWeb(path)("POST", m.RUNTIME, OWNER, {}) == (307, {})
            thread.join(2)
            assert not thread.is_alive()
    [(route, headers, raw)] = seen
    assert route == m.RUNTIME and json.loads(raw) == {}
    assert headers["Host"] == "127.0.0.1:18186" and headers["Origin"] == m.ORIGIN
    assert headers["Authorization"] == "Bearer " + OWNER


@pytest.mark.parametrize("active", ["inactive", "failed", "active"])
def test_active_provisioner_preflight_is_read_only(monkeypatch, active):
    unit = "ear-0123456789ab-accounts.service"
    home = Path("/home/fixture")

    def show(argv, **kw):
        assert argv[:3] == ["/usr/bin/systemctl", "--user", "show"] and argv[-1] == unit
        assert kw["stdin"] == m.subprocess.DEVNULL and "DBUS_SESSION_BUS_ADDRESS" not in kw["env"]
        return SimpleNamespace(
            returncode=0,
            stdout=f"ActiveState={active}\nDropInPaths=\nFragmentPath={home}/.config/systemd/user/{unit}\n".encode(),
        )

    monkeypatch.setattr(m.subprocess, "run", show)
    if active == "active":
        assert m.require_active(unit, home) is None
    else:
        with pytest.raises(m.Refused):
            m.require_active(unit, home)


def test_requires_explicit_mutation_opt_in(capsys):
    with pytest.raises(SystemExit):
        m.main(["--state", "/nowhere", "--owner-file", "/not-read"])
    assert "--create-two-test-accounts" in capsys.readouterr().err


def test_nonacceptance_state_refused_before_credentials_or_http(tmp_path, monkeypatch, capsys):
    p = tmp_path / "ear-production"
    p.mkdir()
    monkeypatch.setattr(m.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(m.os, "getegid", lambda: 1000)
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    monkeypatch.setattr(m, "private_json", lambda _: pytest.fail("secret read"))
    monkeypatch.setattr(m, "PrivateWeb", lambda _: pytest.fail("network access"))
    assert (
        m.main(["--state", str(p), "--owner-file", "/not-read", "--create-two-test-accounts"]) == 1
    )
    assert "dedicated" in capsys.readouterr().err


def test_purge_only_new_fixture_and_preserve_peer_record():
    site = ScriptedSite("purge-enabled")
    erased = []

    def request(method, route, token, data=None):
        if method == "POST" and route.endswith("/purge"):
            assert token == OWNER and len(site.writes) == 2
            name = site.writes[0]
            assert route == m.ACCOUNTS + "/" + name + "/purge" and data == {
                "expected_revision": 1,
                "confirm_subject": name,
            }
            key, row = next((k, v) for k, v in site.accounts.items() if v["subject"] == name)
            erased.append(key)
            site.accounts[key] = row | {
                "state": "removed",
                "purge_state": "completed",
                "revision": 3,
            }
            return 202, site.accounts[key] | {"purge_state": "pending", "revision": 2}
        if token in erased:
            assert method == "GET" and route == "/v1/me"
            return 401, {"code": "unauthenticated"}
        return site(method, route, token, data)

    result = m.check_accounts(
        request, OWNER, timeout=5, purge_new=True, clock=lambda: 0, pause=lambda _: None
    )
    assert len(erased) == 1 and result["peer_record_preserved"] and result["purge_completed"]
