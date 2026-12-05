"""Exercise the candidate worker against a synthetic HTTP Storage peer."""

import json
from dataclasses import replace
from threading import Event

import httpx
import pytest
from ear_attribution.transactions import CommitJournal
from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec, Registry, new_id
from ear_storage_client import Context
from ear_storage_client.remote_errors import AuthenticationError, ResourceLimit, ServiceUnavailable
from pydantic import SecretStr

from tools import mvp_worker as worker


class Stop(Event):
    def __init__(self, state_dir, *, after, stop_on_backoff=False):
        super().__init__()
        self.state_dir, self.after, self.stop_on_backoff = state_dir, after, stop_on_backoff
        self.waits = []

    def wait(self, timeout=None):
        health = json.loads((self.state_dir / "health.json").read_text())["status"]
        self.waits.append((timeout, health))
        if len(self.waits) == self.after or (self.stop_on_backoff and health == "backoff"):
            self.set()
        return self.is_set()


@pytest.fixture
def case(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    cfg = worker.Settings(
        module="attribution",
        consumer="attribution",
        journal_namespace="synthetic",
        state_dir=str(state),
        storage_url="http://synthetic.invalid",
        storage_token=SecretStr("a" * 43),
        cosine_threshold=0.90,
        gps_threshold_m=50.0,
        poll_seconds=0.2,
    )
    calls, faults = [], []
    specs = dict(DEFAULT_REGISTRY.data_types)
    specs["attribution"] = replace(
        specs["attribution"], requires_dependencies=True, supports_reevaluation=True
    )
    registry = Registry(specs, DEFAULT_REGISTRY.event_publishers, DEFAULT_REGISTRY.core_types)
    registry = registry.extend_core(
        DataTypeSpec("attribution_state", "system_record", "attribution"),
        DataTypeSpec("attribution_feedback_result", "system_record", "attribution"),
    )

    def peer(req):
        path = req.url.path
        if path == "/v1/identity":
            return httpx.Response(200, json={"codec": 1, "module": "attribution"})
        if path == "/v1/registry":
            return httpx.Response(
                200,
                json={
                    "codec": 1,
                    "registry": registry.to_json(),
                    "core_types": sorted(registry.core_types),
                },
            )
        calls.append((path, req.content))
        if path == "/v1/consumers/register":
            assert json.loads(req.content)["from_beginning"] is False
            return httpx.Response(200, json={"codec": 1, "status": "ready"})
        if path == "/v1/consumers/fetch":
            code = faults.pop(0)
            if code == "lost":
                raise httpx.ReadError("synthetic lost response", request=req)
            if code == "pending":
                return httpx.Response(200, json={"codec": 1, "status": "pending", "delivery": None})
            return httpx.Response(code, json={"codec": 1, "status": "idle", "delivery": None})
        if path == "/v1/batches":
            return httpx.Response(503, text="synthetic unknown outcome")
        raise AssertionError(f"unexpected HTTP operation: {path}")

    monkeypatch.setattr(worker.httpx, "HTTPTransport", lambda **_: httpx.MockTransport(peer))
    return cfg, state, calls, faults


def test_transient_fetch_recovers_and_resets_backoff(case):
    cfg, state, calls, faults = case
    faults.extend([503, "lost", 200, 503, 200])
    stop = Stop(state, after=5)
    worker.run(cfg, stop)
    assert stop.waits == [
        (1, "backoff"),
        (2, "backoff"),
        (0.2, "ready"),
        (1, "backoff"),
        (0.2, "ready"),
    ]
    assert calls.pop(0)[0] == "/v1/consumers/register"
    assert {path for path, _ in calls} == {"/v1/consumers/fetch"}
    assert len({body for _, body in calls}) == 1
    assert json.loads(calls[0][1])["consumer"] == "attribution"


def test_persistent_fetch_stops_at_budget_without_reregistering(case):
    cfg, state, calls, faults = case
    faults.extend([503] * 9)
    stop = Stop(state, after=99)
    with pytest.raises(ServiceUnavailable):
        worker.run(cfg, stop)
    assert stop.waits == [(n, "backoff") for n in (1, 2, 4, 8, 16, 30, 30, 30)]
    assert calls.pop(0)[0] == "/v1/consumers/register"
    assert len(calls) == 9 and {p for p, _ in calls} == {"/v1/consumers/fetch"}
    assert json.loads((state / "health.json").read_text())["status"] == "failed"


def test_stop_interrupts_backoff(case):
    cfg, state, calls, faults = case
    faults.extend([503, 200])
    worker.run(cfg, Stop(state, after=99, stop_on_backoff=True))
    assert calls.pop(0)[0] == "/v1/consumers/register"
    assert len(calls) == 1
    assert json.loads((state / "health.json").read_text())["status"] == "stopped"


def test_ack_unavailable_does_not_enter_fetch_backoff(case):
    cfg, state_path, _, _ = case
    state = worker.State(cfg)
    stop = Stop(state_path, after=99)
    calls = []

    def peer(req):
        calls.append(req.url.path)
        return httpx.Response(503)

    client = worker.PumpStorage(
        "a" * 43,
        cfg.storage_url,
        state=state,
        stop=stop,
        transport=httpx.MockTransport(peer),
    )
    try:
        client._handlers[cfg.consumer] = lambda _: pytest.fail("handler must not run")
        client._completions[cfg.consumer] = ("ack", "b" * 43)
        with pytest.raises(ServiceUnavailable) as exc:
            client.poll_once(cfg.consumer)
        assert not isinstance(exc.value, worker.AttributionFetchUnavailable)
        assert calls == ["/v1/consumers/ack"]
        assert cfg.consumer in client._completions
    finally:
        client.close()
        state.close()


@pytest.mark.parametrize(("code", "error"), [(401, AuthenticationError), (413, ResourceLimit)])
def test_fetch_permanent_errors_fail_closed(case, code, error):
    cfg, state, calls, faults = case
    faults.append(code)
    stop = Stop(state, after=99)
    with pytest.raises(error):
        worker.run(cfg, stop)
    assert calls.pop(0)[0] == "/v1/consumers/register"
    assert not stop.waits and len(calls) == 1


def namespace(cfg):
    return json.dumps([cfg.journal_namespace, cfg.module, cfg.consumer, cfg.storage_url])


def test_journal_lock_conflict_sends_no_requests(case):
    cfg, state, calls, _ = case
    journal = CommitJournal(state / "journal", namespace=namespace(cfg))
    try:
        stop = Stop(state, after=99)
        with pytest.raises((BlockingIOError, ValueError)):
            worker.run(cfg, stop)
        assert not calls and not stop.waits
    finally:
        journal.close()


def test_pending_unknown_write_stops_before_fetch_without_replanning(case):
    cfg, state, calls, _ = case
    journal = CommitJournal(state / "journal", namespace=namespace(cfg))
    event_id = new_id()
    pending = journal.prepare(event_id, (), Context.system())
    request_id = pending[0]
    journal.close()
    stop = Stop(state, after=99)
    with pytest.raises(worker.CommitUnknown):
        worker.run(cfg, stop)
    assert not stop.waits and [p for p, _ in calls] == ["/v1/batches"]
    assert json.loads(calls[0][1])["request_id"] == request_id
    journal = CommitJournal(state / "journal", namespace=namespace(cfg))
    try:
        assert journal.pending(event_id) == pending
    finally:
        journal.close()
