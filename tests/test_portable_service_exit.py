"""Exercise the real worker lifecycle with synthetic services, no database or network."""

from __future__ import annotations

import asyncio
import json
import sys
from asyncio import selector_events
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from psycopg.errors import ConnectionTimeout, OperationalError


@pytest.fixture
def fixture_service(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/account-runtime"))
    from deploy.portable import service

    monkeypatch.setattr(sys, "argv", ["service.py"])
    monkeypatch.setattr(selector_events, "_HAS_SENDMSG", True)
    grant = dict(database="test", password="secret", port=4222, broker="private", writer="token")
    monkeypatch.setattr(
        service, "Path", Mock(return_value=Mock(read_bytes=lambda: json.dumps(grant)))
    )
    signals = {}
    monkeypatch.setattr(
        asyncio.SelectorEventLoop,
        "add_signal_handler",
        lambda loop, sig, cb: signals.setdefault(sig, cb),
    )

    monkeypatch.setattr(service, "StorageService", Mock())
    return service, signals


@pytest.fixture
def worker(monkeypatch, fixture_service):
    service, signals = fixture_service
    monkeypatch.setattr(service, "_PREBOUND", "plain")
    controller = Mock()
    monkeypatch.setattr(asyncio, "start_unix_server", AsyncMock(return_value=controller))
    journal = Mock()
    monkeypatch.setattr(service, "_PrivateJournal", Mock(return_value=journal))
    monkeypatch.setattr(service, "RemoteStorageClient", Mock(return_value=nullcontext()))
    monkeypatch.setattr(service.httpx, "HTTPTransport", Mock())
    for name in ("RelayStore", "HealthProbe", "lane_provider"):
        monkeypatch.setattr(service, name, Mock())
    monkeypatch.setattr(service, "storage_app", Mock(return_value="storage"))
    monkeypatch.setattr(service, "gateway_app", Mock(return_value="gateway"))
    gateway = Mock()
    gateway.recover_batch.return_value.processed = 0
    monkeypatch.setattr(service, "Gateway", Mock(return_value=gateway))
    listeners = set()
    servers = []

    @contextmanager
    def listener(name):
        listeners.add(name)
        try:
            yield name
        finally:
            listeners.remove(name)

    monkeypatch.setattr(service, "_listener", listener)
    yield service, servers, signals
    assert not listeners
    assert all(server.should_exit for server in servers)
    controller.close.assert_called_once_with()
    journal.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("where", "error", "code"),
    [
        ("relay", ConnectionTimeout, 70),
        ("relay", OperationalError, 71),
        ("relay", TimeoutError, 71),
        ("relay", None, 71),
        ("storage", RuntimeError, 72),
        ("storage", ConnectionTimeout, 70),
        ("storage", asyncio.CancelledError, 72),
        ("gateway", None, 73),
        ("gateway", RuntimeError, 73),
        ("storage_start", RuntimeError, 74),
        ("gateway_start", SystemExit, 75),
        ("gateway_start", ConnectionTimeout, 70),
        ("gateway_recovery", RuntimeError, 75),
        ("early_stop", None, 0),
        ("stop", None, 0),
    ],
)
def test_component_exit(worker, monkeypatch, capsys, where, error, code):
    service, servers, signals = worker
    closed = []

    def finish():
        if error is not None:
            raise error("private-token")

    class Server:
        started = False
        should_exit = False

        def __init__(self, name):
            self.name = name
            servers.append(self)

        async def serve(self, sockets):
            try:
                if where == "early_stop":
                    signals[service.signal.SIGTERM]()
                if where == self.name + "_start":
                    return finish()
                self.started = True
                if where == self.name:
                    return finish()
                while not self.should_exit:
                    await asyncio.sleep(0.001)
            finally:
                closed.append(self.name)

    async def relay(_):
        try:
            if where == "relay":
                return finish()
            if where == "stop":
                signals[service.signal.SIGTERM]()
            await asyncio.Future()
        finally:
            closed.append("relay")

    if where == "gateway_recovery":
        service.Gateway.return_value.recover_batch.side_effect = RuntimeError("private-token")
    monkeypatch.setattr(service, "_server", Server)
    monkeypatch.setattr(service, "run_relay", relay)
    assert service._main() == code
    assert capsys.readouterr() == ("", "")
    assert {server.name for server in servers} <= set(closed)
    assert ("relay" in closed) == (
        where not in {"storage_start", "storage", "gateway_recovery", "early_stop"}
    )


@pytest.mark.parametrize(
    ("component", "error", "expected"),
    [
        ("StorageService", ConnectionTimeout, 70),
        ("RelayStore", OperationalError, 74),
        ("make_conninfo", ValueError, 76),
    ],
)
def test_early_failure_is_silent(fixture_service, monkeypatch, capsys, component, error, expected):
    service, _ = fixture_service
    monkeypatch.setattr(service, component, Mock(side_effect=error("private-token")))
    assert service._main() == expected
    assert capsys.readouterr() == ("", "")
