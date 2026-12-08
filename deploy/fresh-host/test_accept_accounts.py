"""Mock HTTP/lifecycle harness with real stock feedback writes to MemoryStorage.

Exercises the acceptance client, not enrollment, live two-user readiness or a VM.
"""

import fcntl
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


PREVIOUS = "a123456789ab"


def lifecycle_site(previous=None, fault=None):
    site = ScriptedSite("purge-enabled")
    if previous:
        site.accounts["a" * 43] = dict(
            subject=f"accept-{previous}-a",
            role="user",
            state="removed",
            revision=3,
            purge_state="completed",
        )
        site.accounts["b" * 43] = site.account(f"accept-{previous}-b", "user")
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
            erased.append(name)
            if fault == "prior-drift-during-purge":
                site.accounts["b" * 43]["revision"] = 5
            site.accounts[key] = row | {
                "state": "removed",
                "purge_state": fault if fault in {"failed", "pending"} else "completed",
                "revision": 3,
            }
            return 202, site.accounts[key] | {"purge_state": "pending", "revision": 2}
        if site.accounts[token]["subject"] in erased:
            assert method == "GET" and route == "/v1/me"
            return 401, {"code": "unauthenticated"}
        if (
            previous
            and fault == "old-row-drift"
            and method == "GET"
            and route == m.ACCOUNTS
            and site.writes
        ):
            site.accounts["b" * 43]["revision"] = 5
        if (
            fault == "prior-drift-after-purge"
            and erased
            and route.startswith("/v1/records/feedback/")
        ):
            site.accounts["b" * 43]["revision"] = 5
        return site(method, route, token, data)

    return site, request, erased


@pytest.mark.parametrize("previous", [None, PREVIOUS])
def test_purge_only_new_fixture_and_preserve_peer_record(previous):
    site, request, erased = lifecycle_site(previous)
    prior = {k: v.copy() for k, v in site.accounts.items()}
    result = m.check_accounts(
        request,
        OWNER,
        timeout=5,
        purge_new=True,
        after_fixture_run=previous,
        clock=lambda: 0,
        pause=lambda _: None,
    )
    assert erased == [f"accept-{result['fixture_run']}-a"] and result["fixture_run"] != previous
    assert site.writes == [*erased, f"accept-{result['fixture_run']}-b"]
    assert all(site.accounts[k] == v for k, v in prior.items())
    assert result["peer_record_preserved"] and result["purge_completed"]


@pytest.mark.parametrize(
    "fault,match",
    [
        ("failed", "reported failed"),
        ("pending", "timed out waiting for deletion"),
        ("old-row-drift", "unexpected account set"),
        ("prior-drift-during-purge", "peer account changed"),
        ("prior-drift-after-purge", "changed after deletion readback"),
    ],
)
def test_distinct_purge_failures(fault, match):
    _, request, erased = lifecycle_site(PREVIOUS, fault)
    now = [0]
    with pytest.raises(m.Refused, match=match):
        m.check_accounts(
            request,
            OWNER,
            timeout=5,
            purge_new=True,
            after_fixture_run=PREVIOUS,
            clock=lambda: now[0],
            pause=lambda dt: now.__setitem__(0, now[0] + dt),
        )
    assert now[0] == (7 if fault == "pending" else 2)
    assert len(erased) == (0 if fault == "old-row-drift" else 1)


@pytest.mark.parametrize(
    "bad",
    [
        "extra",
        "wrong-run",
        "wrong-role",
        "missing",
        "not-completed",
        "peer-purging",
        "duplicate",
        "no-opt-in",
        "default",
        "nonce-collision",
    ],
)
def test_prior_fixture_refused_before_creating_accounts(bad, monkeypatch):
    site, req, erased = lifecycle_site(PREVIOUS)
    if bad == "extra":
        site.accounts["Y" * 43] = site.account("other", "user")
    if bad == "missing":
        del site.accounts["b" * 43]
    if bad == "not-completed":
        site.accounts["a" * 43]["purge_state"] = "failed"
    if bad == "wrong-role":
        site.accounts["b" * 43]["role"] = "admin"
    if bad == "peer-purging":
        site.accounts["b" * 43]["purge_state"] = "pending"
    if bad == "duplicate":
        site.accounts["Y" * 43] = site.accounts["b" * 43].copy()
    if bad == "nonce-collision":
        monkeypatch.setattr(m.secrets, "token_hex", lambda _: PREVIOUS)
    before = {k: v.copy() for k, v in site.accounts.items()}
    with pytest.raises(m.Refused):
        m.check_accounts(
            req,
            OWNER,
            timeout=5,
            purge_new=bad != "no-opt-in",
            after_fixture_run=(
                None if bad == "default" else "0" * 12 if bad == "wrong-run" else PREVIOUS
            ),
        )
    assert not site.writes and not erased and site.accounts == before


def test_native_acceptance_reader_and_exclusive_fences(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "UID", os.getuid())
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    installer = os.open(root, os.O_DIRECTORY)
    worker = os.open(root, os.O_DIRECTORY)
    try:
        with m.acceptance_locks(root) as pinned:
            # Independent file descriptions, real Linux flock, not a Mock.
            fcntl.flock(worker, fcntl.LOCK_SH | fcntl.LOCK_NB)
            with pytest.raises(BlockingIOError):
                fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(m.Refused, match="another acceptance"), m.acceptance_locks(root):
                pass
            fcntl.flock(worker, fcntl.LOCK_UN)
            pinned()
            with pytest.raises(BlockingIOError):
                fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(installer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(m.Refused, match="maintenance"), m.acceptance_locks(root):
            pass
    finally:
        os.close(installer)
        os.close(worker)
    with m.acceptance_locks(root) as pinned:
        pinned()


@pytest.mark.parametrize("bad", ["mode", "hardlink", "symlink", "contents", "replaced"])
def test_acceptance_lock_must_remain_the_named_private_file(tmp_path, monkeypatch, bad):
    monkeypatch.setattr(m, "UID", os.getuid())
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    p = root / ".accept-accounts.lock"
    if bad == "replaced":
        with pytest.raises(m.Refused, match="untrusted"), m.acceptance_locks(root) as verify:
            p.rename(root / "former")
            p.touch(mode=0o600)
            verify()
        return
    if bad == "symlink":
        p.symlink_to(root / "absent")
    else:
        p.touch(mode=0o600)
        if bad == "hardlink":
            os.link(p, root / "another-name")
        if bad == "mode":
            p.chmod(0o644)
        if bad == "contents":
            p.write_bytes(b"not a lock")
    with pytest.raises((m.Refused, OSError)), m.acceptance_locks(root):
        pass


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "extra-physical",
        "empty-by-default",
        "wrong-plan",
        "wrong-claim",
        "wrong-fingerprint",
        "extra-field",
        "unknown-generation",
        "overlap",
    ],
)
def test_prior_physical_scope(tmp_path, monkeypatch, case):
    monkeypatch.setattr(m, "UID", os.getuid())
    name = f"accept-{PREVIOUS}-b"
    host = tmp_path / "host"
    lanes = host / "lanes"
    lanes.mkdir(parents=True, mode=0o700)
    (lanes / name).mkdir(mode=0o700)
    slot = host / "slot"
    slot.mkdir(mode=0o700)
    pin = slot.stat()
    fp = "8" * 64
    receipt = dict(
        version=1, slot_directory=str(slot), device=pin.st_dev, inode=pin.st_ino, inventory=fp
    )
    if case == "unknown-generation":
        receipt["inode"] = pin.st_ino + 1
    (host / "managed-runtime-owner.json").write_text(json.dumps(receipt))
    plan = dict(
        version=1,
        subject=name,
        fingerprint=fp,
        claim="1" * 24,
        storage_port=10000,
        gateway_port=10001,
        nats_port=10002,
        binding_token="t" * 43,
        pg_password="p" * 43,
        nats_token="n" * 43,
    )
    if case == "wrong-plan":
        plan["subject"] = "other"
    if case == "wrong-fingerprint":
        plan["fingerprint"] = "9" * 64
    if case == "wrong-claim":
        plan["claim"] = "not a claim"
    if case == "overlap":
        plan["storage_port"] = plan["nats_port"]
    if case == "extra-field":
        plan["standby_database"] = True
    if case == "extra-physical":
        (lanes / "extra").mkdir()
    (lanes / name / "plan.json").write_text(json.dumps(plan))
    monkeypatch.setattr(m, "private_json", lambda p: json.loads(p.read_bytes()))
    if case == "ok":
        assert set(m.check_lanes(tmp_path, [name])) == {name}
    else:
        with pytest.raises(m.Refused):
            m.check_lanes(tmp_path, [] if case == "empty-by-default" else [name])


@pytest.mark.parametrize(
    "previous,purge", [(PREVIOUS, []), ("xyz", ["--purge-new-fixture-in-generation", "1" * 64])]
)
def test_cli_continuation_requires_nonce_and_pinned_generation(previous, purge, capsys):
    assert (
        m.main(
            [
                "--state",
                "/not-opened",
                "--owner-file",
                "/not-read",
                "--create-two-test-accounts",
                "--after-fixture-run",
                previous,
                *purge,
            ]
        )
        == 1
    )
    assert "prior fixture requires" in capsys.readouterr().err


@pytest.mark.parametrize(
    "fault", [None, "wrong-genesis", "old-plan-changed", "unexpected-final-lane"]
)
def test_pinned_continuation_cli_under_native_locks(tmp_path, monkeypatch, capsys, fault):
    uid = os.getuid()
    monkeypatch.setattr(m, "UID", uid)
    monkeypatch.setattr(m.pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    root = tmp_path / "test-lifecycle"
    root.mkdir(mode=0o700)
    name = "ear-" + m.hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    owner = root / "owner.json"
    host = root / "host"
    host.mkdir(mode=0o700)
    slot = host / "slot"
    slot.mkdir(mode=0o700)
    lanes = host / "lanes"
    lanes.mkdir(mode=0o700)
    gen = "1" * 64
    new = "23456789abcd"
    oldb = f"accept-{PREVIOUS}-b"
    newb = f"accept-{new}-b"

    def document(path, data):
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    document(owner, {"subject": "owner", "credential": OWNER})
    document(
        root / "installed.json",
        {
            "site": {"root": str(root), "name": name, "lifecycle_profile": "account-purge-v1"},
            "containers": {"api": ["container", "image"]},
        },
    )
    document(
        host / "binding.json",
        dict(
            version=2,
            installation_mode="fresh",
            lifecycle_profile="account-purge-v1",
            device_never_generation=gen,
            api_container_id="container",
            api_image_id="image",
        ),
    )
    document(
        host / "account-service.json",
        dict(version=1, unit=name + "-accounts.service", scope="account-only"),
    )
    pin = slot.stat()
    fp = "8" * 64
    document(
        host / "managed-runtime-owner.json",
        dict(
            version=1, slot_directory=str(slot), device=pin.st_dev, inode=pin.st_ino, inventory=fp
        ),
    )

    def plan(sub, claim, port):
        (lanes / sub).mkdir(mode=0o700, exist_ok=True)
        document(
            lanes / sub / "plan.json",
            dict(
                version=1,
                subject=sub,
                fingerprint=fp,
                claim=claim * 24,
                storage_port=port,
                gateway_port=port + 1,
                nats_port=port + 2,
                binding_token="t" * 43,
                nats_token="n" * 43,
                pg_password="p" * 43,
            ),
        )

    plan(oldb, "b", 20000)
    monkeypatch.setattr(
        m, "private_json", lambda p: json.loads(p.read_bytes())
    )  # pytest lives under /tmp
    monkeypatch.setattr(m, "require_active", lambda *_: None)
    monkeypatch.setattr(m.secrets, "token_hex", lambda _: new)
    site, request, erased = lifecycle_site(PREVIOUS)
    site.polls = {str(i) * 43: 1 for i in range(3, 5)}

    def web(*args):
        with pytest.raises(m.Refused, match="another acceptance"), m.acceptance_locks(root):
            pass
        reader = os.open(root, os.O_DIRECTORY)
        try:
            fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
        finally:
            os.close(reader)
        reply = request(*args)
        if args[0] == "POST" and args[1].endswith("/purge"):
            plan(newb, "c", 21000)
            if fault == "old-plan-changed":
                plan(oldb, "b", 22000)
            if fault == "unexpected-final-lane":
                (lanes / "other").mkdir()
        return reply

    monkeypatch.setattr(m, "PrivateWeb", lambda _: web)
    rc = m.main(
        [
            "--state",
            str(root),
            "--owner-file",
            str(owner),
            "--create-two-test-accounts",
            "--after-fixture-run",
            PREVIOUS,
            "--purge-new-fixture-in-generation",
            gen if fault != "wrong-genesis" else "2" * 64,
        ]
    )
    output = capsys.readouterr()
    assert rc == int(fault is not None)
    assert erased == ([] if fault == "wrong-genesis" else [f"accept-{new}-a"])
    assert OWNER not in output.out + output.err
    if fault is None:
        assert json.loads(output.out)["fixture_run"] == new
    elif fault == "old-plan-changed":
        assert "prior fixture plan changed" in output.err
    elif fault == "unexpected-final-lane":
        assert "unexpected physical lane set" in output.err
    else:
        assert not site.writes and "wrong lifecycle generation" in output.err
