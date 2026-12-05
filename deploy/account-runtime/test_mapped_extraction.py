"""Synthetic, offline stock ticks; no deployment, external services or model calls."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import subprocess
import sys
import traceback
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock

import httpx
import pytest
from ear_api.account_directory import AccountDirectory
from ear_contracts import new_id
from ear_extraction.demo import fixture_registry, submit
from ear_extraction.domain import Command, Interval
from ear_extraction.orchestration import ExtractionService
from ear_storage_client import MemoryStorage
from ear_storage_client.testing import ts
from ear_storage_client.wire import (
    decode_read,
    decode_request,
    encode_read_result,
    encode_result,
)
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import mapped_extraction as gate
finally:
    sys.path.pop(0)

worker = gate.mvp_worker
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux mapped extraction")
SECRET = "x" * 43
CANARY = "SYNTHETIC_PRIVATE_ERROR"
STORAGE = "http://storage.invalid:19001"
GATEWAY = "http://gateway.invalid:19002"


def write(path, document):
    path.write_text(json.dumps(document))
    path.chmod(0o600)


def unlocked(root):
    fd = os.open(root / "directory", os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            assert exc.errno == errno.EAGAIN
            return False
        return True
    finally:
        os.close(fd)


class Peer:
    """Stock remote SDK over MockTransport to a synthetic in-memory wire peer."""

    def __init__(self, root):
        self.root = root
        self.origin = STORAGE
        self.registry = fixture_registry()
        self.memory = MemoryStorage(self.registry)
        self.client = self.memory.client("extraction")
        self.actions = []
        self.at_request = lambda request: None
        self.batches = []
        self.model = Mock()
        self.model.complete.side_effect = AssertionError("model invocation forbidden")
        self.seed = ExtractionService(self.client, self.model)
        self.seed.subscribe()

    def queue(self):
        # The actual stock process claims this manual job, then blocks on its
        # >15-minute managed-notes scope before it can reach a model or snapshot.
        return submit(
            self.memory,
            Command(
                kind="extract",
                interval=Interval(start=ts("2026-01-01T00:00:00Z"), end=ts("2026-01-01T00:16:00Z")),
            ),
        )

    def request(self, request):
        assert unlocked(self.root), "remote I/O must not hold the lifecycle lock"
        assert str(request.url).startswith(self.origin + "/"), "no Gateway/model request allowed"
        assert request.headers["Authorization"] == "Bearer " + SECRET
        path = request.url.path
        self.actions.append(path.rsplit("/", 1)[-1])
        self.at_request(request)
        body = json.loads(request.content or b"{}")
        if path == "/v1/identity":
            result = {"codec": 1, "module": "extraction"}
        elif path == "/v1/consumers/register":
            assert body["consumer"] == "extraction.jobs" and body["from_beginning"] is False
            result = {"codec": 1, "status": "ready"}
        elif path == "/v1/consumers/fetch":
            result = {"codec": 1, "status": "idle", "delivery": None}
        elif path == "/v1/read":
            parsed, values = decode_read(json.dumps(body))
            value = getattr(self.client, parsed.method)(**values)
            result = json.loads(encode_read_result(parsed.method, value))
        elif path == "/v1/batches":
            body.pop("request_id")
            self.batches.append(body)
            operations, context = decode_request(json.dumps(body))
            result = json.loads(encode_result(self.client.write(operations, context)))
        else:
            raise AssertionError("unexpected synthetic request")
        return httpx.Response(200, json=result)


@dataclass(repr=False)
class Lane:
    root: Path
    directory: AccountDirectory
    admin: SecretStr
    user: SecretStr
    peer: Peer
    config: dict
    binding: dict

    def run(self, permit=lambda: True, stop=None):
        return gate.run_lane(self.root, "lane", Event() if stop is None else stop, permit=permit)

    def disable(self):
        self.directory.disable(self.admin, subject="lane", expected_revision=1)

    def save(self):
        write(self.root / "config/extraction.json", self.config)
        write(self.root / "config/binding.json", self.binding)


@pytest.fixture
def lane(tmp_path, monkeypatch):
    for name in (*gate._RO, *gate._RW):
        (tmp_path / name).mkdir(mode=0o700)
    directory = AccountDirectory(tmp_path / "directory/accounts.json")
    admin = directory.bootstrap(subject="operator").credential
    user = directory.create(admin, subject="lane").credential
    assert directory.request_initialization(user) == "pending"
    assert directory.finish_initialization("lane", ready=True)
    info, state = (tmp_path / "directory").stat(), (tmp_path / "extraction-state").stat()
    rule_id = new_id()
    config = {
        "module": "extraction",
        "consumer": "extraction.jobs",
        "storage_url": STORAGE,
        "storage_token": SECRET,
        "gateway_url": GATEWAY,
        "model": "default",
        "journal_namespace": "lane",
        "state_dir": str(tmp_path / "extraction-state"),
        "managed_recording_notes": {
            "rule_id": rule_id,
            "adapter_version": "ear-native/0.1.0+synthetic",
        },
    }
    binding = {
        "version": 1,
        "subject": "lane",
        "storage_url": STORAGE,
        "gateway_url": GATEWAY,
        "storage_token": SECRET,
        "rule_id": rule_id,
        "adapter_version": "ear-native/0.1.0+synthetic",
        "directory_device": info.st_dev,
        "directory_inode": info.st_ino,
        "state_device": state.st_dev,
        "state_inode": state.st_ino,
    }
    peer = Peer(tmp_path)
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **kwargs: httpx.MockTransport(peer.request))
    # Never invoke a scheduler or model, even if future stock behavior changes.
    for owner, name in ((worker, "serve"), (worker.BoundedExtraction, "schedule")):
        monkeypatch.setattr(owner, name, Mock(side_effect=AssertionError("scheduler forbidden")))
    from ear_llm_gateway.client import GatewayClient

    monkeypatch.setattr(
        GatewayClient, "complete", Mock(side_effect=AssertionError("model invocation forbidden"))
    )
    result = Lane(tmp_path, directory, admin, user, peer, config, binding)
    result.save()
    return result


def test_real_stock_tick_uses_exact_binding_and_locked_authority(lane, monkeypatch):
    observed = []
    original_read = gate._PinnedDirectory._read
    original_tick = worker.run_extraction_tick

    def read(store, fd):
        assert not unlocked(lane.root)
        info = os.fstat(fd)
        assert (info.st_dev, info.st_ino) == (
            lane.binding["directory_device"],
            lane.binding["directory_inode"],
        )
        observed.append("locked")
        return original_read(store, fd)

    def tick(config, stop, *, admit):
        assert config.managed_recording_notes.rule_id == lane.binding["rule_id"]
        assert config.schedule is None and config.model == "default"
        return original_tick(config, stop, admit=admit)

    def permit():
        assert unlocked(lane.root)
        return True

    monkeypatch.setattr(gate._PinnedDirectory, "_read", read)
    spy = Mock(side_effect=tick)
    monkeypatch.setattr(worker, "run_extraction_tick", spy)
    assert lane.run(permit) is True
    spy.assert_called_once()
    assert len(observed) >= 4  # startup, subscribe, poll and drain all use the local gate.
    assert lane.peer.actions == ["identity", "identity", "register", "fetch", "read"]
    assert lane.peer.batches == []
    assert (
        json.loads((lane.root / "extraction-state/health.json").read_bytes())["status"] == "stopped"
    )
    lane.peer.model.complete.assert_not_called()


@pytest.mark.parametrize(
    "state", ["disabled", "removed", "pending", "blocked", "uninitialized", "missing"]
)
def test_host_true_cannot_grant_lifecycle_or_unready_account(lane, state):
    if state == "disabled":
        lane.disable()
    elif state == "removed":
        lane.directory.remove(lane.admin, subject="lane", expected_revision=1)
    elif state == "missing":
        # Keep the real marked directory valid; the worker's requested subject is absent.
        write_path = lane.root / "directory/accounts.json"
        data = json.loads(write_path.read_bytes())
        data["accounts"] = [row for row in data["accounts"] if row["subject"] != "lane"]
        write(write_path, data)
    else:
        path = lane.root / "directory/accounts.json"
        data = json.loads(path.read_bytes())
        next(row for row in data["accounts"] if row["subject"] == "lane")["initialization"] = state
        write(path, data)
    if state == "missing":
        with pytest.raises(gate.ExtractionUnavailable):
            lane.run()
    else:
        assert lane.run() is False
    assert not lane.peer.actions and not list((lane.root / "extraction-state").iterdir())


@pytest.mark.parametrize("at", ["permit", "identity", "register", "fetch", "query"])
def test_disable_race_refuses_next_stock_phase(lane, at):
    jobs = [lane.peer.queue(), lane.peer.queue()]
    original = {key: lane.peer.client.get_system_record(key) for key in jobs}
    changed = False

    def disable():
        nonlocal changed
        if not changed:
            changed = True
            lane.disable()

    def permit():
        assert unlocked(lane.root)
        if at == "permit":
            disable()
        return True

    def request(req):
        if req.url.path.rsplit("/", 1)[-1] == at or (
            at == "query" and req.url.path == "/v1/read" and b'"query"' in req.content
        ):
            disable()

    lane.peer.at_request = request
    assert lane.run(permit) is False
    assert changed and not lane.peer.batches
    assert {key: lane.peer.client.get_system_record(key) for key in jobs} == original
    count = len(lane.peer.actions)
    assert lane.run() is False and len(lane.peer.actions) == count


def test_real_claim_finishes_after_disable_but_next_job_is_retained(lane):
    jobs = [lane.peer.queue(), lane.peer.queue()]
    disabled = False

    def at_request(req):
        nonlocal disabled
        if req.url.path == "/v1/batches" and not disabled:
            # This stock process phase was admitted before the HTTP CAS.
            lane.disable()
            disabled = True

    lane.peer.at_request = at_request
    assert lane.run() is True
    runs = [lane.peer.client.get_system_record(key) for key in jobs]
    assert sorted(run.payload["status"] for run in runs) == ["blocked", "queued"]
    done = next(run for run in runs if run.payload["status"] == "blocked")
    assert done.payload["attempts"] == 1
    assert done.payload["error"] == "managed_notes_interval_too_long"
    assert done.payload["gateway_calls"] == []
    assert disabled and len(lane.peer.batches) == 2  # real claim CAS and real terminal write
    before = list(lane.peer.actions)
    assert lane.run() is False and lane.peer.actions == before


@pytest.mark.parametrize("value", [False, None, 1, "continue"])
def test_host_veto_or_non_boolean_never_opens_clients(lane, value):
    assert lane.run(lambda: value) is False
    assert not lane.peer.actions and not list((lane.root / "extraction-state").iterdir())


def test_stop_before_or_during_gate_never_opens_clients(lane):
    stop = Event()
    stop.set()
    assert lane.run(Mock(side_effect=AssertionError("permit called")), stop) is False
    stop.clear()

    def permit():
        stop.set()
        return True

    assert lane.run(permit, stop) is False
    assert not lane.peer.actions and not list((lane.root / "extraction-state").iterdir())


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("storage_url", "http://other-storage.invalid:19001"),
        ("gateway_url", "http://other-gateway.invalid:19002"),
        ("storage_token", "y" * 43),
        ("journal_namespace", "other"),
        ("state_dir", "/other/extraction-state"),
        ("module", "dependency"),
        ("consumer", "dependency.changes"),
        ("model", "other"),
        ("max_jobs_per_tick", 2),
        ("max_events_per_tick", 2),
        ("managed_recording_notes", None),
        (
            "managed_recording_notes",
            {"rule_id": new_id(), "adapter_version": "ear-native/0.1.0+synthetic"},
        ),
        (
            "managed_recording_notes",
            {"rule_id": new_id(), "adapter_version": "ear-native/0.1.0+other"},
        ),
        ("schedule", {"start": "2026-01-01T00:00:00Z", "every_seconds": 60}),
        ("storage_token", CANARY),
    ],
)
def test_wrong_worker_binding_fails_before_network_or_state(lane, key, value):
    lane.config[key] = value
    lane.save()
    with pytest.raises(gate.ExtractionUnavailable) as error:
        lane.run()
    assert str(error.value) == gate._UNAVAILABLE and error.value.__context__ is None
    assert CANARY not in "".join(traceback.format_exception(error.value))
    assert not lane.peer.actions and not list((lane.root / "extraction-state").iterdir())


@pytest.mark.parametrize("root", ["directory", "extraction-state"])
def test_copied_or_replaced_directory_cannot_rebind_authority_or_state(lane, root):
    old = lane.root / root
    old.rename(lane.root / (root + "-old"))
    old.mkdir(mode=0o700)
    if root == "directory":
        for name in ("accounts.json", "accounts.json.initialized"):
            (old / name).write_bytes((lane.root / "directory-old" / name).read_bytes())
            (old / name).chmod(0o600)
    with pytest.raises(gate.ExtractionUnavailable):
        lane.run()
    assert not lane.peer.actions


def test_fd_identity_is_rechecked_after_last_path_check(lane, monkeypatch):
    original = gate._PinnedDirectory.runtime_admission

    def admission(store, subject):
        path = lane.root / "directory"
        path.rename(lane.root / "retired-directory")
        path.mkdir(mode=0o700)
        for name in ("accounts.json", "accounts.json.initialized"):
            (path / name).write_bytes((lane.root / "retired-directory" / name).read_bytes())
            (path / name).chmod(0o600)
        return original(store, subject)

    monkeypatch.setattr(gate._PinnedDirectory, "runtime_admission", admission)
    with pytest.raises(gate.ExtractionUnavailable):
        lane.run()
    assert not lane.peer.actions


@pytest.mark.parametrize("change", ["config", "binding", "marker", "mode", "symlink"])
def test_mutation_at_permit_is_closed(lane, change):
    def permit():
        if change in {"config", "binding"}:
            if change == "config":
                lane.config["storage_token"] = "y" * 43
            else:
                lane.binding["storage_token"] = "y" * 43
            lane.save()
        elif change == "marker":
            (lane.root / "directory/accounts.json.initialized").unlink()
        elif change == "mode":
            (lane.root / "config/extraction.json").chmod(0o644)
        else:
            path = lane.root / "config/extraction.json"
            path.rename(path.with_name("saved.json"))
            path.symlink_to(path.with_name("saved.json"))
        return True

    with pytest.raises(gate.ExtractionUnavailable):
        lane.run(permit)
    assert not lane.peer.actions


def test_unknown_stock_failure_has_no_secret_context(lane, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError(SECRET + CANARY)

    monkeypatch.setattr(worker, "run_extraction_tick", fail)
    with pytest.raises(gate.ExtractionUnavailable) as error:
        lane.run()
    assert error.value.__context__ is None
    rendered = "".join(traceback.format_exception(error.value))
    assert SECRET not in rendered and CANARY not in rendered


@pytest.mark.parametrize(
    ("script", "permit", "expected"),
    [
        ('print(\'{"status":"tick"}\')', True, "unknown"),
        ('print(\'{"status":"not_admitted"}\'); raise SystemExit(3)', True, False),
        (
            'print(\'{"status":"at_gate"}\', flush=True); assert input() == "continue"; '
            'print(\'{"status":"at_gate"}\', flush=True); assert input() == "continue"; '
            'print(\'{"status":"tick"}\')',
            True,
            True,
        ),
        (
            'print(\'{"status":"at_gate"}\', flush=True); '
            'assert not __import__("sys").stdin.read(); '
            'print(\'{"status":"not_admitted"}\'); raise SystemExit(3)',
            False,
            False,
        ),
        (
            'print(\'{"status":"at_gate"}\', flush=True); assert input() == "continue"; '
            'print(\'{"status":"tick"}\'); print("extra")',
            True,
            "unknown",
        ),
        ('raise RuntimeError("' + CANARY + SECRET + '")', True, "unknown"),
    ],
)
def test_host_protocol_is_synchronous_and_strict(script, permit, expected):
    launcher = (sys.executable, "-I", "-B", "-c", script)
    callback = gate.bind_tick(launcher)
    if expected == "unknown":
        with pytest.raises(gate.ExtractionUnavailable) as error:
            callback(Event(), lambda: permit)
        assert error.value.__context__ is None
        assert CANARY not in "".join(traceback.format_exception(error.value))
    else:
        assert callback(Event(), lambda: permit) is expected


def test_host_stop_after_continue_drains_then_vetoes_new_phase(tmp_path):
    marker = tmp_path / "finished"
    script = """
import pathlib, sys, time
print('{"status":"at_gate"}', flush=True)
assert input() == 'continue'
time.sleep(0.05)
pathlib.Path(sys.argv[1]).touch()
print('{"status":"at_gate"}', flush=True)
assert not sys.stdin.read()
print('{"status":"not_admitted"}', flush=True)
raise SystemExit(3)
"""
    stop = Event()

    def permit():
        if marker.exists():
            stop.set()
        # The second gate observes stop only AFTER the host callback returns.
        return True

    assert (
        gate.call_lane((sys.executable, "-I", "-B", "-c", script, str(marker)), stop, permit)
        is False
    )
    assert marker.exists()


def test_cli_failure_emits_only_closed_metadata():
    result = subprocess.run(
        [sys.executable, "-B", str(HERE / "mapped_extraction.py"), CANARY + SECRET],
        capture_output=True,
        timeout=10,
        check=False,
        env={},
    )
    assert result.returncode == 1 and result.stderr == b""
    assert result.stdout == b'{"status":"unavailable"}\n'


@pytest.mark.parametrize("disable", [False, True])
def test_real_host_child_stock_bridge_over_synthetic_loopback(lane, disable):
    """Exercise actual framing and stock HTTP; only namespace posture is a fixture."""
    peer = lane.peer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def handle_request(self):
            request = httpx.Request(
                self.command,
                peer.origin + self.path,
                headers=dict(self.headers),
                content=self.rfile.read(int(self.headers.get("Content-Length", "0"))),
            )
            response = peer.request(request)
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        do_GET = do_POST = handle_request

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    peer.origin = f"http://127.0.0.1:{server.server_port}"
    lane.config["storage_url"] = lane.binding["storage_url"] = peer.origin
    lane.save()
    # Trusted test-only wrapper: same UID temporary roots, NOT proof of a mapped
    # mount/UID launcher. main, _permit, run_lane and all stock worker code are real.
    script = """
import pathlib, sys
sys.path.insert(0, sys.argv[1])
import mapped_extraction as gate
gate._ROOT = pathlib.Path(sys.argv[2])
gate._posture = lambda root: None
sys.argv = [sys.argv[0], "lane"]
raise SystemExit(gate.main())
"""
    calls = 0

    def permit():
        nonlocal calls
        assert unlocked(lane.root)
        calls += 1
        if disable and calls == 3:  # after subscribe, before the stock poll
            lane.disable()
        return True  # Deliberately stale host permission cannot override disable.

    try:
        callback = gate.bind_tick(
            (sys.executable, "-I", "-B", "-c", script, str(HERE), str(lane.root))
        )
        assert callback(Event(), permit) is (not disable)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    assert calls >= 3
    assert peer.actions == ["identity", "identity", "register"] + (
        [] if disable else ["fetch", "read"]
    )
    assert peer.batches == []


@pytest.mark.parametrize("key", ["subject", "directory_inode", "state_inode", "rule_id"])
def test_wrong_launcher_binding_refuses_before_stock_tick(lane, key):
    lane.binding[key] = {
        "subject": "other",
        "directory_inode": lane.binding["directory_inode"] + 1,
        "state_inode": lane.binding["state_inode"] + 1,
        "rule_id": new_id(),
    }[key]
    lane.save()
    with pytest.raises(gate.ExtractionUnavailable):
        lane.run()
    assert not lane.peer.actions and not list((lane.root / "extraction-state").iterdir())


def test_real_lifecycle_lock_contention_is_closed_without_remote_work(lane):
    fd = os.open(lane.root / "directory", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(gate.ExtractionUnavailable):
            lane.run()
    finally:
        os.close(fd)
    assert not lane.peer.actions


def test_stock_state_namespace_cannot_be_adopted_from_another_lane(lane):
    write(lane.root / "extraction-state/identity.json", {"binding": "other-lane"})
    with pytest.raises(gate.ExtractionUnavailable):
        lane.run()
    assert not lane.peer.actions
    assert json.loads((lane.root / "extraction-state/identity.json").read_bytes()) == {
        "binding": "other-lane"
    }


def test_host_never_reports_tick_after_its_own_veto():
    script = """
import sys
print('{"status":"at_gate"}', flush=True)
assert input() == 'continue'
print('{"status":"at_gate"}', flush=True)
assert not sys.stdin.read()
print('{"status":"tick"}')
"""
    decisions = iter((True, False))
    with pytest.raises(gate.ExtractionUnavailable):
        gate.call_lane((sys.executable, "-I", "-B", "-c", script), Event(), lambda: next(decisions))


def test_binding_freezes_launcher_without_implicit_work(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("binding must not launch work")

    monkeypatch.setattr(gate.subprocess, "Popen", forbidden)
    argv = [sys.executable, "-I", "-B", "-c", "raise SystemExit(3)"]
    tick = gate.bind_tick(argv)
    argv[0] = "/not-the-reviewed-launcher"
    observed = []
    monkeypatch.setattr(
        gate, "call_lane", lambda fixed, stop, permit: observed.append(fixed) or False
    )
    assert tick(Event(), lambda: True) is False
    assert observed == [(sys.executable, "-I", "-B", "-c", "raise SystemExit(3)")]


@pytest.mark.parametrize("frame", [b"", b"grant\n", b"continue", b"continue\nextra", b"continue\n"])
def test_local_handshake_accepts_only_literal_host_continuation(frame):
    # Test _permit itself, not a look-alike worker script. It never grants work.
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import mapped_extraction as gate
allowed = gate._permit()
print("allowed" if allowed else "denied", flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(HERE)],
        input=frame,
        capture_output=True,
        timeout=10,
        check=False,
        env={},
    )
    assert result.returncode == 0 and result.stderr == b""
    assert result.stdout == gate._GATE + (b"allowed\n" if frame == gate._CONTINUE else b"denied\n")
