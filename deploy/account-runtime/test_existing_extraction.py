"""Local retained stock worker + synthetic Storage/Gateway; no target/model/data."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sys
import traceback
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from ear_api.account_directory import AccountDirectory
from ear_api.config import Settings as APISettings
from ear_contracts import new_id
from ear_extraction.demo import DemoGateway, fixture
from ear_extraction.domain import Call, Command, Interval, Rule
from ear_extraction.orchestration import ExtractionService
from ear_storage_client import AppendRaw, Context, Create, Query, Update
from ear_storage_client.testing import make_raw, ts
from ear_storage_client.wire import decode_read, decode_request, encode_read_result, encode_result
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import existing_extraction as gate
    from existing_accounts import CatalogBinding, ExistingAccounts, ExistingBinding, account_digest
finally:
    sys.path.pop(0)

worker = gate.mvp_worker
SECRET = "x" * 43
CANARY = "SYNTHETIC_PRIVATE_ERROR"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="local Linux runtime")


def put(path, data):
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def private(path):
    path.mkdir(mode=0o700)
    return path


def pin(path, *, digest=False):
    info = path.stat()
    return {
        "path": str(path),
        "kind": "directory" if path.is_dir() else "file",
        "device": info.st_dev,
        "inode": info.st_ino,
        "uid": info.st_uid,
        "gid": info.st_gid,
        "mode": info.st_mode & 0o777,
        **({"sha256": hashlib.sha256(path.read_bytes()).hexdigest()} if digest else {}),
    }


def snapshot(root):
    return {
        str(p.relative_to(root)): (p.stat().st_ino, p.read_bytes())
        for p in root.rglob("*")
        if p.is_file() and p.name != "health.json"
    }


def unlocked(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True
    finally:
        os.close(fd)


class Peer:
    """Real SDK wire and memory transactions, fixed synthetic Gateway responses."""

    def __init__(self, directory, config):
        self.directory, self.config = directory, config
        self.memory, self.ids = fixture()
        self.client = self.memory.client("extraction")
        self.rule_id = new_id()
        self.client.write(
            [
                Create(
                    "rule",
                    self.rule_id,
                    Rule(scope="original", instruction="original").model_dump(),
                )
            ],
            Context.system(),
        ).check()
        self.client.write(
            [
                Update(
                    "rule",
                    self.rule_id,
                    1,
                    Rule(scope="original", instruction="retained instruction v2").model_dump(),
                )
            ],
            Context.system(),
        ).check()
        self.events, self.calls, self.batches, self.gateway_calls = [], [], [], []
        self.snapshots = {}
        self.before_request = lambda request: None
        self.loss = None

    def queue(self, interval=None):
        interval = interval or Interval(
            start=ts("2026-11-05T09:00:00Z"), end=ts("2026-11-05T09:10:00Z")
        )
        raw = make_raw(
            "feedback",
            {
                "module": "extraction",
                "command": Command(kind="extract", interval=interval).model_dump(mode="json"),
            },
            start="2026-11-05T10:00:00Z",
            channel="api",
        )
        event = (
            self.memory.client("api")
            .write([AppendRaw(raw)], Context.feedback(raw.id))
            .check()
            .events[0]
        )
        self.events.append(event)
        return event.event_id

    def request(self, request):
        assert unlocked(self.directory.parent), "HTTP while holding lifecycle lock"
        assert request.headers["Authorization"] == "Bearer " + SECRET
        self.before_request(request)
        body = json.loads(request.content or b"{}")
        path = request.url.path
        self.calls.append((str(request.url), body))
        if str(request.url).startswith(self.config["gateway_url"] + "/"):
            if path.endswith("/reconcile"):
                return httpx.Response(200, json={"record_saved": True, "status": "unknown"})
            assert path == "/v1/complete", "no fallback/probe endpoint"
            assert body["model"] == self.config["model"]
            self.gateway_calls.append(body)
            if self.loss == "gateway":
                self.loss = None
                raise httpx.ReadError(CANARY)
            call = Call.model_validate({key: body[key] for key in Call.model_fields if key in body})
            return httpx.Response(
                200,
                json={
                    "call_id": body["call_id"],
                    "record_saved": True,
                    "output": DemoGateway().complete(call),
                },
            )
        assert str(request.url).startswith(self.config["storage_url"] + "/")
        if path == "/v1/identity":
            result = {"codec": 1, "module": "extraction"}
        elif path == "/v1/registry":
            result = {
                "codec": 1,
                "registry": self.memory.registry.to_json(),
                "core_types": sorted(self.memory.registry.core_types),
            }
        elif path.startswith("/v1/consumers/"):
            assert body["consumer"] == self.config["consumer"]
            if path.endswith("/register"):
                assert body["from_beginning"] is False
                result = {"codec": 1, "status": "ready"}
            elif path.endswith("/fetch"):
                result = {"codec": 1, "status": "idle", "delivery": None}
                if self.events:
                    result = {
                        "codec": 1,
                        "status": "delivery",
                        "delivery": {
                            "event": self.events[0].model_dump(mode="json"),
                            "delivery_token": "d" * 43,
                        },
                    }
            else:
                assert path.endswith("/ack")
                if self.loss == "ack":
                    # Handler committed, ACK outcome unknown; broker redelivers
                    # after restart so the real durable processed marker matters.
                    self.loss = None
                    raise httpx.ReadError(CANARY)
                self.events.pop(0)
                result = {"codec": 1, "status": "acked"}
        elif path == "/v1/snapshots":
            sid = new_id()
            ctx = self.client.snapshot()
            self.snapshots[sid] = ctx, ctx.__enter__()
            result = {"codec": 1, "lease": {"snapshot_id": sid}}
        elif path.startswith("/v1/snapshots/") and request.method == "DELETE":
            ctx, _ = self.snapshots.pop(path.split("/")[-1])
            ctx.__exit__(None, None, None)
            result = {"codec": 1}
        elif path == "/v1/read":
            read, values = decode_read(request.content)
            reader = self.snapshots[read.snapshot_id][1] if read.snapshot_id else self.client
            result = json.loads(
                encode_read_result(read.method, getattr(reader, read.method)(**values))
            )
        elif path == "/v1/batches":
            body.pop("request_id")
            self.batches.append(body)
            ops, context = decode_request(json.dumps(body))
            result = json.loads(encode_result(self.client.write(ops, context)))
            if self.loss == "commit" and any(
                op["body"].get("payload", {}).get("status") == "succeeded" for op in body["ops"]
            ):
                self.loss = None
                raise httpx.ReadError(CANARY)
        else:
            raise AssertionError("unexpected synthetic request")
        return httpx.Response(200, json=result)


@dataclass
class Local:
    root: Path
    accounts: ExistingAccounts
    binding: ExistingBinding
    directory: AccountDirectory
    admin: SecretStr
    config: dict
    peer: Peer
    owner: gate.LocalGatewayOwner
    verify: Mock
    enabled: Mock

    @property
    def directory_path(self):
        return self.directory._file.path

    def bind(self, **overrides):
        info = self.directory_path.parent.stat()
        return gate.bind_local_tick(
            self.binding,
            **{
                "accounts": self.accounts,
                "directory": self.directory_path,
                "directory_identity": (info.st_dev, info.st_ino),
                "enabled": self.enabled,
                "gateway_owner": self.owner,
                "verify_gateway_owner": self.verify,
                **overrides,
            },
        )

    def disable(self):
        self.directory.disable(self.admin, subject=self.binding.subject, expected_revision=1)

    def revise_fixture(self, **changes):
        # Test-only re-pin of operator-reviewed fixtures; never a production API.
        self.config.update(changes)
        path = Path(self.binding.resources["extraction_config"].path)
        put(path, self.config)
        state = Path(self.config["state_dir"])
        put(
            state / "identity.json",
            {"binding": worker.state_binding(worker.Settings.model_validate(self.config))},
        )
        document = json.loads(self.accounts.path.read_bytes())
        entry = document["accounts"][0]
        for role, p in (
            ("extraction_config", path),
            ("extraction_identity", state / "identity.json"),
        ):
            entry["resources"][role] = pin(p, digest=True)
        put(self.accounts.path, document)
        self.accounts = ExistingAccounts(self.accounts.path, tuple(self.accounts.accounts.values()))
        self.binding = self.accounts.load()[self.binding.subject]
        self.owner = replace(
            self.owner, binding_fingerprint=CatalogBinding.from_binding(self.binding).fingerprint
        )
        self.verify.return_value = self.owner


@pytest.fixture
def local(tmp_path, monkeypatch):
    directory = AccountDirectory(private(tmp_path / "authority") / "accounts.json")
    admin = directory.bootstrap(subject="operator").credential
    entries, settings, configs = [], [], []
    for i, subject in enumerate(("old-a", "old-b")):
        user = directory.create(admin, subject=subject).credential
        assert directory.request_initialization(user) == "pending"
        assert directory.finish_initialization(subject, ready=True)
        root = private(tmp_path / subject)
        state = private(root / "original-state")
        config = {
            "module": "extraction",
            "consumer": "extraction.jobs",
            "storage_url": f"http://storage-{subject}.invalid",
            "storage_token": SECRET,
            "gateway_url": f"http://gateway-{subject}.invalid",
            "model": "retained-model",
            "journal_namespace": f"original.journal.{i}",
            "state_dir": str(state),
            "max_jobs_per_tick": 1,
            "schedule": {"start": "2026-01-01T00:00:00Z", "every_seconds": 3600},
        }
        worker.State(worker.Settings.model_validate(config)).close()  # fixture creation ONLY
        put(state / "retained-progress.json", {"sequence": 137})
        put(root / "extraction.json", config)
        put(root / "storage.json", {"retained": True})
        put(root / "gateway-journal.json", {"sequence": 211})
        profile = private(root / "profile")
        put(profile / "profile.json", {"model": "retained-model"})
        account = APISettings.model_validate(
            {
                "storage_url": config["storage_url"],
                "bindings": [
                    {
                        "subject": subject,
                        "role": "user",
                        "token": str(i) * 43,
                        "storage_token": str(i + 2) * 43,
                    }
                ],
            }
        )
        settings.append(account)
        configs.append(config)
        entries.append(
            {
                "kind": "existing",
                "subject": subject,
                "api_sha256": account_digest(account),
                **{
                    key: config[key]
                    for key in ("storage_url", "gateway_url", "consumer", "journal_namespace")
                },
                "modules": {
                    name: {
                        "state": "pending" if name == "recording" else "bound",
                        "enabled": name != "recording",
                    }
                    for name in ("storage", "recording", "extraction", "gateway")
                },
                "resources": {
                    "storage_config": pin(root / "storage.json", digest=True),
                    "extraction_config": pin(root / "extraction.json", digest=True),
                    "extraction_state": pin(state),
                    "extraction_identity": pin(state / "identity.json", digest=True),
                    "extraction_lock": pin(state / "runtime.lock"),
                    "gateway_journal": pin(root / "gateway-journal.json"),
                    "profile_directory": pin(profile),
                },
            }
        )
    manifest = private(tmp_path / "trusted") / "bindings.json"
    put(manifest, {"version": 1, "accounts": entries})
    accounts = ExistingAccounts(manifest, tuple(settings))
    binding = accounts.load()["old-a"]
    owner = gate.LocalGatewayOwner(
        CatalogBinding.from_binding(binding).fingerprint, "synthetic-live-owner-1"
    )
    peer = Peer(directory._file.path, configs[0])
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **_: httpx.MockTransport(peer.request))
    monkeypatch.setattr(
        httpx.AsyncHTTPTransport,
        "handle_async_request",
        Mock(side_effect=AssertionError("network forbidden")),
    )
    for obj, name in ((worker, "serve"), (worker.BoundedExtraction, "schedule")):
        monkeypatch.setattr(obj, name, Mock(side_effect=AssertionError("timer forbidden")))
    return Local(
        tmp_path,
        accounts,
        binding,
        directory,
        admin,
        configs[0],
        peer,
        owner,
        Mock(return_value=owner),
        Mock(return_value=True),
    )


def test_real_stock_claim_write_original_namespace_rules_and_state(local, monkeypatch):
    before = snapshot(local.root)
    rule = local.peer.client.get(local.peer.rule_id)
    job = local.peer.queue()
    seen = []
    original = worker.State

    def state(config, *, existing_only):
        assert existing_only is True
        assert config == worker.Settings.model_validate(local.config)
        assert config.managed_recording_notes is None
        assert config.schedule is not None  # retained, not activated
        seen.append(config)
        return original(config, existing_only=existing_only)

    monkeypatch.setattr(worker, "State", state)
    tick = local.bind()
    assert not local.peer.calls and not seen and local.verify.call_count == 0
    assert tick(Event(), lambda: True)
    run = local.peer.client.get_system_record(job)
    assert run.payload["status"] == "succeeded" and run.payload["attempts"] == 1, run.payload.get(
        "error"
    )
    assert local.peer.client.count(Query("artifact")) == 1
    assert local.peer.client.count(Query("activity")) == 1
    assert local.peer.client.get(local.peer.rule_id) == rule
    assert rule.version == 2
    assert any(
        c["data"].get("rule", {}).get("payload", {}).get("instruction") == "retained instruction v2"
        for c in local.peer.gateway_calls
    )
    assert len(local.peer.gateway_calls) == 3
    assert len(seen) == 1 and local.verify.call_count >= 5
    assert snapshot(local.root) == before
    batches, calls = list(local.peer.batches), list(local.peer.gateway_calls)
    assert tick(Event(), lambda: True)
    assert local.peer.batches == batches and local.peer.gateway_calls == calls
    assert snapshot(local.root) == before


@pytest.mark.parametrize("loss", ["gateway", "commit", "ack"])
def test_lost_receipt_does_not_replay_stock_work(local, loss):
    job = local.peer.queue()
    local.peer.loss = loss
    tick = local.bind()
    with suppress(gate.ExistingExtractionUnavailable):
        tick(Event(), lambda: True)
    assert local.peer.loss is None, "fault must actually fire"
    old_calls = list(local.peer.gateway_calls)
    run = local.peer.client.get_system_record(job)
    if loss == "gateway":
        assert run.payload["status"] == "blocked"
        assert run.payload["error"] == "gateway_outcome_unknown"
    # Fresh callback/client on the SAME state/storage, not just in-process cache.
    assert local.bind()(Event(), lambda: True)
    if loss != "ack":
        assert local.peer.gateway_calls == old_calls
    else:
        assert len(local.peer.gateway_calls) == 3  # first actual process, not re-admission
    assert local.peer.client.get_system_record(job).payload["attempts"] == 1
    assert local.peer.client.count(Query("artifact")) == (0 if loss == "gateway" else 1)


@pytest.mark.parametrize(
    "phase", ["permit", "identity", "register", "fetch", "query", "claim", "gateway"]
)
def test_disable_between_phases_drains_but_never_claims_next(local, phase):
    local.revise_fixture(max_jobs_per_tick=2)  # original bound, not silently rewritten
    jobs = [local.peer.queue(), local.peer.queue()]
    changed = False

    def disable():
        nonlocal changed
        if not changed:
            local.disable()
            changed = True

    def request(req):
        path = req.url.path
        body = json.loads(req.content or b"{}")
        if (
            path.endswith("/" + phase)
            or (phase == "query" and path == "/v1/read" and body.get("method") == "query")
            or (
                phase == "claim"
                and path == "/v1/batches"
                and any(
                    op["body"].get("payload", {}).get("status") == "running" for op in body["ops"]
                )
            )
            or (phase == "gateway" and path == "/v1/complete")
        ):
            disable()

    def permit():
        assert unlocked(local.directory_path.parent)
        if phase == "permit":
            disable()
        return True  # stale host continuation cannot override local lifecycle

    local.peer.before_request = request
    tick = local.bind()
    tick(Event(), permit)
    assert changed
    runs = [local.peer.client.get_system_record(job) for job in jobs]
    assert runs[1] is None  # a tick polls only one delivery, no second fetch
    if phase in {"claim", "gateway"}:
        assert runs[0].payload["status"] == "succeeded"  # admitted process drains
    else:
        assert runs[0] is None or runs[0].payload["attempts"] == 0
        assert not local.peer.gateway_calls
    before = list(local.peer.calls)
    assert tick(Event(), lambda: True) is False
    assert local.peer.calls == before


@pytest.mark.parametrize("value", [False, None, 1, "continue"])
def test_literal_host_veto_before_state(local, monkeypatch, value):
    tick = local.bind()
    monkeypatch.setattr(worker, "State", Mock(side_effect=AssertionError("State forbidden")))
    before = snapshot(local.root)
    assert tick(Event(), lambda: value) is False
    assert not local.peer.calls and snapshot(local.root) == before


@pytest.mark.parametrize("phase", ["entry", "permit", "owner"])
def test_stop_before_admission(local, monkeypatch, phase):
    stop = Event()
    if phase == "entry":
        stop.set()

    def permit():
        if phase == "permit":
            stop.set()
        return True

    def owner():
        if phase == "owner":
            stop.set()
        return local.owner

    local.verify.side_effect = owner
    tick = local.bind()
    monkeypatch.setattr(worker, "State", Mock(side_effect=AssertionError("State forbidden")))
    assert tick(stop, permit) is False and not local.peer.calls


@pytest.mark.parametrize("value", [False, None, 1])
def test_module_policy_is_authoritative_and_unknown_is_not_disabled(local, value):
    local.enabled.return_value = value
    tick = local.bind()
    if value is False:
        assert tick(Event(), lambda: True) is False
    else:
        with pytest.raises(gate.ExistingExtractionUnavailable):
            tick(Event(), lambda: True)
    assert not local.peer.calls


@pytest.mark.parametrize(
    "fault",
    [
        "identity-missing",
        "lock-missing",
        "identity-wrong",
        "config",
        "state-replaced",
        "lock-replaced",
        "journal-replaced",
    ],
)
@pytest.mark.parametrize("after_bind", [False, True])
def test_retained_evidence_fails_before_real_state_constructor(
    local, monkeypatch, fault, after_bind
):
    tick = local.bind() if after_bind else None
    root = Path(local.config["state_dir"])
    if fault == "identity-missing":
        (root / "identity.json").unlink()
    elif fault == "lock-missing":
        (root / "runtime.lock").unlink()
    elif fault == "identity-wrong":
        put(root / "identity.json", {"binding": "wrong"})
    elif fault == "config":
        path = Path(local.binding.resources["extraction_config"].path)
        path.write_bytes(path.read_bytes() + b" ")
    else:
        path = (
            root
            if fault == "state-replaced"
            else (
                root / "runtime.lock"
                if fault == "lock-replaced"
                else Path(local.binding.resources["gateway_journal"].path)
            )
        )
        old = path.rename(path.with_name(path.name + "-saved"))
        if old.is_dir():
            private(path)
        else:
            path.write_bytes(old.read_bytes())
            path.chmod(0o600)
    before = snapshot(local.root)
    ctor = Mock(side_effect=AssertionError("State must not initialize missing evidence"))
    monkeypatch.setattr(worker, "State", ctor)
    with pytest.raises(gate.ExistingExtractionUnavailable):
        (tick or local.bind())(Event(), lambda: True)
    ctor.assert_not_called()
    assert not local.peer.calls and snapshot(local.root) == before


@pytest.mark.parametrize("name", ["identity.json", "runtime.lock"])
def test_stock_existing_constructor_has_no_create_fallback_in_handoff_gap(local, name):
    config = worker.Settings.model_validate(local.config)
    target = Path(config.state_dir) / name
    target.unlink()
    before = snapshot(local.root)
    with pytest.raises(FileNotFoundError):
        worker.State(config, existing_only=True)
    assert not target.exists() and snapshot(local.root) == before


@pytest.mark.parametrize("proof", ["bool", "dict", "owner", "binding", "exception"])
def test_live_gateway_proof_is_typed_fixed_local_and_secret_free(local, proof):
    tick = local.bind()
    if proof == "exception":
        local.verify.side_effect = RuntimeError(SECRET + CANARY)
    else:
        local.verify.return_value = {
            "bool": True,
            "dict": {"token": SECRET, "status": "ready"},
            "owner": replace(local.owner, owner_id="replacement-process"),
            "binding": replace(local.owner, binding_fingerprint="0" * 64),
        }[proof]
    with pytest.raises(gate.ExistingExtractionUnavailable) as error:
        tick(Event(), lambda: True)
    assert error.value.__context__ is None
    assert CANARY not in "".join(traceback.format_exception(error.value))
    assert not local.peer.calls
    with pytest.raises(TypeError):
        local.bind(mapped=True)  # local proof has no target-mode escape hatch


def test_live_owner_rechecked_after_http_before_next_claim(local):
    job = local.peer.queue()

    def request(req):
        if req.url.path == "/v1/consumers/fetch":
            local.verify.return_value = replace(local.owner, owner_id="replacement")

    local.peer.before_request = request
    with pytest.raises(gate.ExistingExtractionUnavailable):
        local.bind()(Event(), lambda: True)
    assert local.peer.client.get_system_record(job).payload["attempts"] == 0
    assert not local.peer.gateway_calls


def test_real_lifecycle_fd_lock_and_state_exclusion(local, monkeypatch):
    read = gate._PinnedDirectory._read
    seen = []

    def locked(store, fd):
        assert not unlocked(local.directory_path.parent)
        seen.append(os.fstat(fd).st_ino)
        return read(store, fd)

    monkeypatch.setattr(gate._PinnedDirectory, "_read", locked)
    tick = local.bind()
    state = worker.State(worker.Settings.model_validate(local.config), existing_only=True)
    try:
        with pytest.raises(gate.ExistingExtractionUnavailable):
            tick(Event(), lambda: True)
        assert not local.peer.calls
    finally:
        state.close()
    assert tick(Event(), lambda: True)
    assert seen and set(seen) == {local.directory_path.parent.stat().st_ino}


def test_transcript_scope_preserved_and_managed_api_still_strict(local):
    window = Interval(start=ts("2026-11-05T09:00:00Z"), end=ts("2026-11-05T09:10:00Z"))
    local.revise_fixture(
        schedule=None,
        transcript_only=True,
        transcript_summary_rule_id=local.peer.rule_id,
        transcript_windows=[window.model_dump(mode="json")],
    )
    config = worker.Settings.model_validate(local.config)
    with pytest.raises(ValueError, match="managed_tick_requires_recording_notes_profile"):
        worker.run_extraction_tick(config, Event(), admit=lambda: True)
    outside = Interval(start=window.start, end=ts("2026-11-05T09:11:00Z"))
    job = local.peer.queue(outside)
    rule = local.peer.client.get(local.peer.rule_id)
    assert local.bind()(Event(), lambda: True)
    run = local.peer.client.get_system_record(job)
    assert run.payload["status"] == "blocked"
    assert not local.peer.gateway_calls
    assert local.peer.client.get(local.peer.rule_id) == rule
    assert worker.load_config(local.binding.resources["extraction_config"].path) == config


@pytest.mark.parametrize("veto", ["lifecycle", "host", "module", "stop"])
def test_already_queued_jobs_stop_at_next_process_admission(local, veto):
    local.revise_fixture(max_jobs_per_tick=2)
    jobs = [local.peer.queue(), local.peer.queue()]
    seed = ExtractionService(local.peer.client, Mock())
    for event in local.peer.events:
        seed.handle_event(event)  # retained queue from before this worker invocation
    local.peer.events.clear()
    stop = Event()
    host = True
    changed = False

    def request(req):
        nonlocal changed, host
        if req.url.path == "/v1/complete" and not changed:
            changed = True
            if veto == "lifecycle":
                local.disable()
            elif veto == "module":
                local.enabled.return_value = False
            elif veto == "stop":
                stop.set()
            else:
                host = False

    local.peer.before_request = request
    tick = local.bind()
    assert tick(stop, lambda: host) is False
    assert changed
    runs = [local.peer.client.get_system_record(job) for job in jobs]
    assert sorted(r.payload["status"] for r in runs) == ["queued", "succeeded"]
    assert sorted(r.payload["attempts"] for r in runs) == [0, 1]
    assert len(local.peer.gateway_calls) == 3
    assert local.peer.client.count(Query("artifact")) == 1


@pytest.mark.parametrize("state", ["disabled", "removed", "pending", "uninitialized", "missing"])
def test_lifecycle_never_overridden_by_live_owner_or_host_true(local, state):
    if state == "disabled":
        local.disable()
    elif state == "removed":
        local.directory.remove(local.admin, subject=local.binding.subject, expected_revision=1)
    else:
        data = json.loads(local.directory_path.read_bytes())
        if state == "missing":
            data["accounts"] = [
                a for a in data["accounts"] if a["subject"] != local.binding.subject
            ]
        else:
            next(a for a in data["accounts"] if a["subject"] == local.binding.subject)[
                "initialization"
            ] = state
        put(local.directory_path, data)
    tick = local.bind()
    if state == "missing":
        with pytest.raises(gate.ExistingExtractionUnavailable):
            tick(Event(), lambda: True)
    else:
        assert tick(Event(), lambda: True) is False
    assert not local.peer.calls


def test_copied_authority_is_not_the_pinned_writer_inode(local):
    tick = local.bind()
    path = local.directory_path.parent
    old = path.rename(path.with_name("retired-authority"))
    private(path)
    for file in old.iterdir():
        if file.is_file():
            (path / file.name).write_bytes(file.read_bytes())
            (path / file.name).chmod(0o600)
    with pytest.raises(gate.ExistingExtractionUnavailable):
        tick(Event(), lambda: True)
    assert not local.peer.calls


def test_unsupported_retained_consumer_is_rejected_not_renamed(local):
    document = json.loads(local.accounts.path.read_bytes())
    entry = document["accounts"][0]
    entry["consumer"] = local.config["consumer"] = "old.consumer.custom"
    path = Path(entry["resources"]["extraction_config"]["path"])
    put(path, local.config)
    identity = Path(entry["resources"]["extraction_identity"]["path"])
    put(
        identity,
        {
            "binding": hashlib.sha256(
                json.dumps(
                    [
                        "extraction",
                        entry["consumer"],
                        entry["journal_namespace"],
                        entry["storage_url"],
                    ]
                ).encode()
            ).hexdigest()
        },
    )
    entry["resources"]["extraction_config"] = pin(path, digest=True)
    entry["resources"]["extraction_identity"] = pin(identity, digest=True)
    put(local.accounts.path, document)
    local.accounts = ExistingAccounts(local.accounts.path, tuple(local.accounts.accounts.values()))
    local.binding = local.accounts.load()[local.binding.subject]
    local.owner = replace(
        local.owner, binding_fingerprint=CatalogBinding.from_binding(local.binding).fingerprint
    )
    before = snapshot(local.root)
    with pytest.raises(gate.ExistingExtractionUnavailable):
        local.bind()
    assert snapshot(local.root) == before and not local.peer.calls


def test_original_general_scope_and_preexisting_scheduled_job_are_not_managed(local):
    # Seed a previously queued timer job, NOT a timer started by the new entry.
    # Its original 20-minute interval would be rejected by managed notes.
    interval = Interval(start=ts("2026-11-05T09:00:00Z"), end=ts("2026-11-05T09:20:00Z"))
    seed = ExtractionService(local.peer.client, Mock())
    [job] = seed.schedule(interval)
    before = snapshot(local.root)
    tick = local.bind()
    assert tick(Event(), lambda: True)
    run = local.peer.client.get_system_record(job)
    assert run.payload["status"] == "succeeded" and run.payload["scheduled"] is True
    assert run.payload["command"]["interval"] == interval.model_dump(mode="json")
    assert local.peer.client.count(Query("extraction_run")) == 1
    assert local.peer.client.count(Query("artifact")) == 1
    assert snapshot(local.root) == before
    assert tick(Event(), lambda: True)
    assert local.peer.client.count(Query("extraction_run")) == 1
    assert len(local.peer.gateway_calls) == 3


def bind_alias_fixture(local):
    from existing_accounts import SameStorageProof
    from test_existing_accounts import SyntheticIdentityStorage

    # Change only disposable API-side fixture settings. The original extraction
    # config, consumer and persistent State identity are NEVER recreated here.
    accounts = tuple(local.accounts.accounts.values())
    api = accounts[0].model_copy(update={"storage_url": "http://api-old-a.invalid:8000"})
    document = json.loads(local.accounts.path.read_bytes())
    entry = document["accounts"][0]
    entry.update(
        storage_url=api.storage_url,
        storage_urls={
            "api": api.storage_url,
            "native": "http://native-old-a.invalid:18100",
            "extraction": local.config["storage_url"],
        },
        api_sha256=account_digest(api),
    )
    native = local.root / "old-a" / "original-native.json"
    put(native, {"storage_url": entry["storage_urls"]["native"], "storage_token": "N" * 43})
    entry["resources"]["recording_config"] = pin(native, digest=True)
    put(local.accounts.path, document)
    binding = ExistingBinding.model_validate(entry)
    peer = SyntheticIdentityStorage(
        {
            api.bindings[0].storage_token.get_secret_value(): "api",
            SECRET: "extraction",
            "N" * 43: "adapter",
        }
    )
    peer.memory = local.peer.memory  # Both aliases address this SAME synthetic Storage.
    proof = SameStorageProof(CatalogBinding.from_binding(binding).fingerprint, peer.transport)
    local.accounts = ExistingAccounts(
        local.accounts.path, (api, accounts[1]), same_storage={binding.subject: proof}
    )
    local.binding = local.accounts.load()[binding.subject]
    local.owner = replace(local.owner, binding_fingerprint=proof.binding_fingerprint)
    local.verify.return_value = local.owner
    return peer


def test_alias_tick_preserves_extraction_url_state_identity_and_consumer(local, monkeypatch):
    identity = Path(local.binding.resources["extraction_identity"].path).read_bytes()
    config = Path(local.binding.resources["extraction_config"].path).read_bytes()
    peer = bind_alias_fixture(local)
    before = snapshot(local.root)
    job = local.peer.queue()
    original = worker.State
    seen = []

    def state(settings, *, existing_only):
        assert existing_only is True
        assert settings.storage_url == local.config["storage_url"] != local.binding.storage_url
        seen.append(settings.storage_url)
        return original(settings, existing_only=existing_only)

    monkeypatch.setattr(worker, "State", state)
    assert local.bind()(Event(), lambda: True)
    assert len(seen) == 1
    assert local.peer.client.get_system_record(job).payload["status"] == "succeeded"
    assert Path(local.binding.resources["extraction_identity"].path).read_bytes() == identity
    assert Path(local.binding.resources["extraction_config"].path).read_bytes() == config
    assert snapshot(local.root) == before
    assert len(peer.calls) > 4  # Live credential evidence rechecked, not cached.
    assert all(local.binding.storage_url not in url for url, _ in local.peer.calls)


@pytest.mark.parametrize("fault", ["missing-proof", "revoked", "wrong-identity"])
def test_alias_identity_failure_precedes_state_consumer_and_gateway(local, monkeypatch, fault):
    peer = bind_alias_fixture(local)
    tick = local.bind()
    if fault == "missing-proof":
        local.accounts.same_storage.clear()
    elif fault == "revoked":
        peer.credentials.clear()
    else:
        peer.credentials[SECRET] = "api"
    before = snapshot(local.root)
    monkeypatch.setattr(worker, "State", Mock(side_effect=AssertionError("State forbidden")))
    with pytest.raises(gate.ExistingExtractionUnavailable):
        tick(Event(), lambda: True)
    assert not local.peer.calls
    assert snapshot(local.root) == before
