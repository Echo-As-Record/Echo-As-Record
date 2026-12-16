"""Synthetic Compose start contract. No privileged operations or containers."""

import asyncio
import importlib
import json
import runpy
import socket
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from ear_contracts import new_id

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
CLAIM = "a" * 24
PRINCIPAL = new_id()
PROFILE = "model-A1.2_3"
POLICY = {"principal": PRINCIPAL, "profile": PROFILE}
GRANT = {
    "database": "ear_c32_" + CLAIM,
    "port": 30245,
    "password": "p" * 43,
    "broker": "b" * 43,
    "writer": "w" * 43,
}
START = {"op": "start", "grant": GRANT, "claim": CLAIM, "resume": True}


@pytest.fixture
def supervisor(monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY))
    folder = DEPLOY / "portable/compose-isolation"
    # Load just the jail owner's stdlib files, without exporting their generic
    # names into the test process or touching a real ledger.
    for name in ("backend", "ledger"):
        monkeypatch.setitem(
            sys.modules, name, SimpleNamespace(**runpy.run_path(str(folder / f"{name}.py")))
        )
    daemon = SimpleNamespace(**runpy.run_path(str(folder / "daemon.py")))
    daemon.ledger.runtime_digest = Mock(return_value="fixture")
    daemon.ledger.bind = Mock(return_value=20001)
    monkeypatch.setattr(daemon.Lease, "run", AsyncMock())
    request = AsyncMock()
    monkeypatch.setitem(daemon.Server.handle.__globals__, "_read", request)
    server = daemon.Server(())
    # Observe in this process what the isolated ledger helper would receive.
    server._bind = AsyncMock(side_effect=daemon.ledger.bind)

    def handle(document):
        request.return_value = document
        left, right = socket.socketpair()
        with left, right:
            asyncio.run(server.handle(left))
            return right.recv(32)

    link = importlib.import_module("portable.link")

    def client(publication):
        sent = Mock(side_effect=ConnectionAbortedError)
        monkeypatch.setattr(link, "_request", sent)
        lane = SimpleNamespace(plan=SimpleNamespace(claim=CLAIM))
        with (
            pytest.raises(ConnectionAbortedError),
            link.compose_worker(None, lane, GRANT, True, None, None, None, publication=publication),
        ):
            pytest.fail("unexpected lease")
        return json.loads(json.dumps(sent.call_args.args[0]))

    return daemon, handle, client


@pytest.mark.parametrize("publication", [None, (PRINCIPAL, PROFILE), (PRINCIPAL, "a" * 128)])
def test_publication_applies_only_to_current_start(supervisor, publication):
    daemon, handle, client = supervisor
    expected = ["/usr/local/bin/python3.12", "-IB", "/service.py"]
    envelope = client(publication)
    if publication is not None:
        assert envelope == START | {
            "publication": {"principal": publication[0], "profile": publication[1]}
        }
        expected += ["--publication", *publication]
    else:
        assert envelope == START
    assert handle(envelope) == b""
    daemon.ledger.bind.assert_called_once_with(CLAIM, GRANT, True, "fixture")
    daemon.Lease.run.assert_awaited_once_with(publication=publication, model_port=False)
    assert daemon.backend._service_argv(publication) == expected
    assert handle(START) == b""
    daemon.Lease.run.assert_awaited_with(publication=None, model_port=False)
    assert daemon.ledger.bind.call_args_list[0] == daemon.ledger.bind.call_args_list[1]


@pytest.mark.parametrize(
    "policy",
    [
        None,
        False,
        [],
        [PRINCIPAL, PROFILE],
        {},
        {"principal": PRINCIPAL},
        POLICY | {"argv": []},
        POLICY | {"home": "/tmp"},
        POLICY | {"token": "redacted"},
    ],
)
def test_only_exact_publication_shape_is_accepted(supervisor, policy):
    daemon, handle, _ = supervisor
    assert handle(START | {"publication": policy}) == b"no\n"
    assert handle(START | {"publication": POLICY, "argv": []}) == b"no\n"
    assert handle({"op": "gateway", "claim": CLAIM, "publication": POLICY}) == b"no\n"
    daemon.ledger.bind.assert_not_called()
    daemon.Lease.run.assert_not_awaited()


@pytest.mark.parametrize(
    "key,value",
    [
        ("principal", None),
        ("principal", True),
        ("principal", "A" + PRINCIPAL[1:]),
        ("principal", PRINCIPAL[:14] + "4" + PRINCIPAL[15:]),
        ("principal", "x" * 43),
        ("profile", 42),
        ("profile", ["abc"]),
        ("profile", ""),
        ("profile", "--help"),
        ("profile", "~/user"),
        ("profile", "/etc"),
        ("profile", "../escape"),
        ("profile", "ear-native/1.0.0+test"),
        ("profile", "a\n"),
        ("profile", "x" * 129),
        ("profile", "a;echo"),
        ("profile", "a\x00"),
        ("profile", "标签"),
    ],
)
def test_reject_bad_values_before_ledger_or_launch(supervisor, key, value):
    daemon, handle, client = supervisor
    policy = POLICY | {key: value}
    fields = policy["principal"], policy["profile"]
    with pytest.raises(ValueError):
        client(fields)
    with pytest.raises(ValueError):
        daemon.backend._service_argv(fields)
    assert handle(START | {"publication": policy}) == b"no\n"
    daemon.ledger.bind.assert_not_called()
    daemon.Lease.run.assert_not_awaited()


def test_grant_secrets_never_become_arguments(supervisor):
    daemon, handle, client = supervisor
    for field in ("password", "writer", "broker"):
        with pytest.raises(ValueError):
            client((PRINCIPAL, GRANT[field]))
        assert handle(START | {"publication": POLICY | {"profile": GRANT[field]}}) == b"no\n"
    daemon.ledger.bind.assert_not_called()


def test_optional_model_port_never_persists_as_implicit_grant(supervisor):
    daemon, handle, _ = supervisor
    assert handle(START | {"model_port": "true"}) == b"no\n"
    daemon.Lease.run.assert_not_awaited()
    assert handle(START | {"model_port": True}) == b""
    daemon.Lease.run.assert_awaited_once_with(publication=None, model_port=True)
    assert handle(START) == b""
    daemon.Lease.run.assert_awaited_with(publication=None, model_port=False)


@pytest.mark.parametrize("granted", [False, True])
@pytest.mark.parametrize("present", [False, True])
def test_spawn_verifies_current_model_grant(supervisor, monkeypatch, tmp_path, granted, present):
    daemon, _, _ = supervisor
    spawn = daemon.backend.spawn_service
    grants = tmp_path / "grants"
    grants.mkdir()
    (grants / "lane.json").write_text("{}")
    checked = set()

    def check(path, owner, group, mode):
        assert owner == 0 and group == 20001
        assert path.parent == grants and stat.S_IFMT(path.lstat().st_mode) == stat.S_IFMT(mode)
        checked.add(path.name)

    fork = Mock(return_value=("synthetic", None))
    monkeypatch.setitem(spawn.__globals__, "_service_root", lambda _: tmp_path)
    monkeypatch.setitem(spawn.__globals__, "_check", check)
    monkeypatch.setitem(spawn.__globals__, "_spawn", fork)
    monkeypatch.chdir(grants)  # Keep AF_UNIX addresses short under long pytest temp roots.
    for name in ("broker.sock", ".s.PGSQL.5432", *(("model.sock",) if present else ())):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(name)
    if granted != present:
        with pytest.raises((FileNotFoundError, PermissionError)):
            spawn(20001, model_port=granted)
        fork.assert_not_called()
    else:
        assert spawn(20001, model_port=granted) == ("synthetic", None)
        assert checked == {path.name for path in grants.iterdir()}
