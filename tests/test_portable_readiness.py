"""Exercise the host's real readiness loop without services, credentials or wall-clock waits."""

import json
import socket
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

PRIVATE = "synthetic-private"
STORAGE = Path("/private/storage.sock")
GATEWAY = Path("/private/gateway.sock")
HEALTH, IDENTITY, STATS = "/health/ready", "/v1/identity", "/v1/stats"
PROBES = [HEALTH, IDENTITY, STATS]


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds == 0.1
        self.now += seconds


@pytest.fixture
def host(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/account-runtime"))
    from deploy.portable import runtime

    clock = Clock()
    monkeypatch.setattr(runtime, "time", clock)
    calls = []
    plan = SimpleNamespace(
        subject=PRIVATE, storage_url="http://storage.invalid", gateway_url="http://model.invalid"
    )
    entries = {
        role: {"token": PRIVATE + role} for role in ("api_user", "llm_gateway", "extraction")
    }
    remote = Mock()
    subscribe = Mock(return_value=nullcontext(remote))
    monkeypatch.setattr(runtime, "RemoteStorageClient", subscribe)

    def run(*, resume=True, fault=None, check=None):
        def request(req):
            path = req.url.path
            calls.append(path)
            assert set(req.extensions["timeout"].values()) == {3}
            assert req.url.host == ("model.invalid" if path == STATS else "storage.invalid")
            role = {IDENTITY: "api_user", STATS: "llm_gateway"}.get(path)
            assert req.headers.get("authorization") == (
                "Bearer " + PRIVATE + role if role else None
            )
            if fault is not None and (response := fault(path)) is not None:
                return response
            return httpx.Response(200, json={"module": "api", "codec": 1})

        def fence():
            calls.append("check")
            if check:
                check()

        monkeypatch.setattr(runtime, "http", lambda _: nullcontext(httpx.MockTransport(request)))
        return runtime._verify(
            Mock(spec=runtime.Lane, plan=plan), entries, STORAGE, GATEWAY, fence, resume=resume
        )

    return SimpleNamespace(run=run, clock=clock, calls=calls, remote=remote, subscribe=subscribe)


def summary(capsys, result, elapsed, attempts, stage, last_ok, reason, retry="none"):
    assert capsys.readouterr() == (
        "",
        f"account {result} elapsed_ms={elapsed} attempts={attempts} stage={stage} "
        f"last_ok={last_ok} reason={reason} last_retry={retry}\n",
    )


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("delayed", [False, True])
def test_success_order_and_gateway_wait(host, capsys, resume, delayed):
    def recovering(path):
        if delayed and path == STATS and host.calls.count(path) == 1:
            raise httpx.ReadTimeout(PRIVATE)

    assert host.run(resume=resume, fault=recovering) is None
    attempts = 2 if delayed else 1
    assert host.calls == ["check", *PROBES] * attempts + ["check"]
    if resume:
        host.subscribe.assert_not_called()
    else:
        assert host.subscribe.call_args.args == (PRIVATE + "extraction", "http://storage.invalid")
        assert host.subscribe.call_args.kwargs["timeout"] == 5
        host.remote.subscribe.assert_called_once()
    summary(
        capsys,
        "ready",
        100 if delayed else 0,
        attempts,
        "complete",
        "supervision" if resume else "subscribe",
        "ok",
        "gateway-stats:timeout" if delayed else "none",
    )


@pytest.mark.parametrize(
    "path,stage,last_ok,reason",
    [
        (HEALTH, "storage-health", "supervision", "http-status"),
        (HEALTH, "storage-health", "supervision", "transport"),
        (IDENTITY, "storage-identity", "storage-health", "timeout"),
        (IDENTITY, "storage-identity", "storage-health", "mismatch"),
        (STATS, "gateway-stats", "storage-identity", "http-status"),
        (STATS, "gateway-stats", "storage-identity", "transport"),
    ],
)
def test_retry_deadline_and_short_circuit(host, capsys, path, stage, last_ok, reason):
    def fault(current):
        if current == path:
            host.clock.now += 2.5
            if reason == "transport":
                raise httpx.ConnectError(str(STORAGE))
            if reason == "timeout":
                raise httpx.ReadTimeout(PRIVATE)
            if reason == "mismatch":
                return httpx.Response(200, json={"module": PRIVATE, "codec": 1})
            return httpx.Response(503, text=PRIVATE)

    with pytest.raises(RuntimeError, match="account service verification failed"):
        host.run(fault=fault, resume=False)
    assert host.calls == ["check", *PROBES[: PROBES.index(path) + 1]] * 8
    host.subscribe.assert_not_called()
    summary(capsys, "readiness-failed", 20800, 8, stage, last_ok, "deadline", f"{stage}:{reason}")


@pytest.mark.parametrize(
    "status,error,reason",
    [(403, httpx.HTTPStatusError, "http-status"), (200, json.JSONDecodeError, "invalid-json")],
)
def test_identity_errors_do_not_retry(host, capsys, status, error, reason):
    def fault(path):
        if path == IDENTITY:
            return httpx.Response(status, text=PRIVATE)

    with pytest.raises(error):
        host.run(fault=fault)
    assert host.calls == ["check", HEALTH, IDENTITY]
    summary(capsys, "readiness-failed", 0, 1, "storage-identity", "storage-health", reason)


def test_supervision_failure_is_not_a_gateway_timeout(host, capsys):
    error = RuntimeError(PRIVATE)
    check = Mock(side_effect=[None, error])

    def fault(path):
        if path == STATS:
            raise httpx.ConnectError(PRIVATE)

    with pytest.raises(RuntimeError) as raised:
        host.run(fault=fault, check=check)
    assert raised.value is error
    assert host.calls == ["check", *PROBES, "check"]
    summary(
        capsys,
        "readiness-failed",
        100,
        2,
        "supervision",
        "storage-identity",
        "error",
        "gateway-stats:transport",
    )


@pytest.mark.parametrize("exited", [True, False])
def test_native_supervision_distinguishes_exit_from_bridge(host, monkeypatch, capsys, exited):
    from deploy.portable import runtime

    lane = Mock(spec=runtime.Lane, root=Path("/private") / PRIVATE)
    worker = Mock(returncode=0)
    worker.poll.side_effect = [None, 0 if exited else None, 0]
    bridge = Mock()
    bridge.failed.is_set.side_effect = [False, True]
    monkeypatch.setattr(runtime, "child_directory", Mock())
    monkeypatch.setattr(runtime, "write_document", Mock())
    monkeypatch.setattr(runtime, "listener", lambda _: nullcontext())
    monkeypatch.setattr(runtime, "Bridge", lambda: nullcontext(bridge))
    monkeypatch.setattr(runtime.jail, "Lane", Mock())
    monkeypatch.setattr(runtime.jail, "start_worker", Mock(return_value=worker))
    with (
        runtime.native_worker(
            Mock(), Mock(), lane.root, lane, {}, False, Mock(), Mock(), Mock()
        ) as check,
        pytest.raises(RuntimeError, match="isolated account service stopped"),
    ):
        host.run(resume=False, check=check)
    host.subscribe.assert_not_called()
    event = "worker-exited" if exited else "bridge-stopped"
    assert capsys.readouterr() == (
        "",
        f"account {event}\naccount readiness-failed elapsed_ms=0 attempts=1 stage=supervision "
        "last_ok=gateway-stats reason=error last_retry=none\n",
    )


def test_failed_log_sink_does_not_mask_success_or_original_error(host, monkeypatch):
    from deploy.portable import runtime

    sink = Mock()
    sink.write.side_effect = OSError(PRIVATE)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(stderr=sink))
    assert host.run() is None
    failure = RuntimeError(PRIVATE)
    with pytest.raises(RuntimeError) as raised:
        host.run(check=Mock(side_effect=failure))
    assert raised.value is failure
    assert sink.write.call_count == 2


def test_subscribe_transport_error_is_not_retried(host, capsys):
    host.remote.subscribe.side_effect = httpx.ReadTimeout(PRIVATE)
    with pytest.raises(httpx.ReadTimeout):
        host.run(resume=False)
    assert host.calls == ["check", *PROBES, "check"]
    host.remote.subscribe.assert_called_once()
    summary(capsys, "readiness-failed", 0, 1, "subscribe", "supervision", "timeout")


@pytest.mark.parametrize(
    "reply,error,result",
    [
        (b"ok\n", None, "accepted"),
        (b"no\n", RuntimeError, "rejected"),
        (TimeoutError(PRIVATE), TimeoutError, "timeout"),
        (ConnectionResetError(PRIVATE), ConnectionResetError, "transport"),
        (b"", RuntimeError, "invalid-ack"),
    ],
)
def test_lease_ack_is_separate_from_readiness(monkeypatch, capsys, reply, error, result):
    from deploy.portable import link

    clock = Clock()
    monkeypatch.setattr(link, "time", clock)
    lease = Mock()

    def receive(size, flags):
        assert (size, flags) == (3, socket.MSG_WAITALL)
        clock.now += 5
        if isinstance(reply, Exception):
            raise reply
        return reply

    lease.recv.side_effect = receive
    monkeypatch.setattr(link, "unix", Mock(return_value=lease))
    monkeypatch.setattr(link, "peer", lambda _: (1, 0, 0))
    lease.__enter__ = Mock(return_value=lease)
    lease.__exit__ = Mock(return_value=False)
    bridge = Mock()
    monkeypatch.setattr(link, "Bridge", lambda: nullcontext(bridge))
    lane = SimpleNamespace(plan=SimpleNamespace(claim=PRIVATE))
    with (
        pytest.raises(error) if error else nullcontext(),
        link.compose_worker(None, lane, {"password": PRIVATE}, True, None, None, None),
    ):
        assert not error
    lease.settimeout.assert_called_once_with(15)
    assert bridge.route.call_count == (0 if error else 2)
    assert capsys.readouterr() == ("", f"account lease-ack elapsed_ms=5000 result={result}\n")
