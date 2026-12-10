"""Split-service tests: synthetic dependencies plus explicit real loopback binds.

Temporary SQLite is real stock Journal; MemoryStorage is the only audit target.
No launcher, namespace or service manager is run. Mapped mount/UID posture tests
are metadata simulations, not deployment acceptance.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sys
import threading
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import httpx
import pytest
from ear_contracts import LLMCallRecord, new_id
from ear_llm_gateway import Gateway
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.journal import Journal
from ear_llm_gateway.models import CallRequest, GatewayError
from ear_storage_client import Context, MemoryStorage, PutSystemRecord

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_services as m
    from provision_accounts import Lane, Plan
finally:
    sys.path.pop(0)

EXCLUSIVE_BIND = m._listen


def dump(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)


def config():
    return {
        "version": 1,
        "subject": "alice",
        "storage_url": "http://127.0.0.1:18001",
        "gateway_port": 18002,
        "storage_token": "s" * 43,
        "approved_base_urls": ["https://synthetic.example/v1"],
    }


@pytest.fixture(autouse=True)
def no_live_operations(monkeypatch):
    monkeypatch.syspath_prepend(str(HERE))  # Match script execution for role-local imports.

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected live service/network/child operation")

    monkeypatch.setattr(m, "_listen", forbidden)
    monkeypatch.setattr(m, "_Server", forbidden)
    monkeypatch.setattr("ear_storage.relay.run_relay", forbidden)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden)
    monkeypatch.setattr(importlib.import_module("subprocess"), "Popen", forbidden)


@pytest.fixture
def journal_root(tmp_path):
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    return root


def test_stock_journal_receipt_restart_and_both_flocks(journal_root):
    root = journal_root
    with m.open_journal(root, "alice", initialize=True) as journal:
        assert isinstance(journal, Journal) and journal.path == str(root / "journal.sqlite3")
        receipt = json.loads((root / m._RECEIPT).read_bytes())
        assert receipt["database"] == list(m._identity((root / m._DB).stat()))
        with pytest.raises((ValueError, BlockingIOError)), m.open_journal(root, "alice"):
            pytest.fail("two wrapper writers")
        with (
            pytest.raises(ValueError, match="journal_already_owned"),
            closing(Journal(journal.path)),
        ):
            pytest.fail("old stock writer was not excluded")
    original = (root / m._DB).stat().st_ino
    with m.open_journal(root, "alice"):
        assert (root / m._DB).stat().st_ino == original
    with pytest.raises(ValueError), m.open_journal(root, "bob"):
        pytest.fail("wrong subject accepted")
    assert not (root / "gateway.sqlite3").exists()


@pytest.mark.parametrize(
    "change",
    [
        "db_missing",
        "receipt_missing",
        "lock_missing",
        "db_replaced",
        "receipt_partial",
        "receipt_inode",
        "lock_replaced",
    ],
)
def test_resume_never_creates_or_adopts(journal_root, change):
    root = journal_root
    with m.open_journal(root, "alice", initialize=True):
        pass
    if change.endswith("missing"):
        (
            root
            / {"db_missing": m._DB, "receipt_missing": m._RECEIPT, "lock_missing": m._LOCK}[change]
        ).unlink()
    elif change == "db_replaced":
        (root / m._DB).rename(root / "retained.sqlite3")
        with closing(Journal(str(root / m._DB))):
            pass
        # Keep only allowed names so the inode receipt, not the inventory, rejects it.
        (root / "retained.sqlite3").unlink()
    elif change == "lock_replaced":
        (root / m._LOCK).rename(root / "retained.lock")
        dump(root / m._LOCK, {"version": 1, "subject": "alice"})
        (root / "retained.lock").unlink()
    elif change == "receipt_partial":
        (root / m._RECEIPT).write_text("{")
    else:
        receipt = json.loads((root / m._RECEIPT).read_bytes())
        receipt["database"][1] += 1
        dump(root / m._RECEIPT, receipt)
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    with pytest.raises((OSError, ValueError)), m.open_journal(root, "alice"):
        pytest.fail("adopted unknown restart")
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_crash_pre_receipt_is_unknown_not_adoptable(journal_root, monkeypatch):
    def crash(*args):
        raise RuntimeError("synthetic pre-receipt crash")

    monkeypatch.setattr(m, "_write_new", crash)
    with pytest.raises(RuntimeError), m.open_journal(journal_root, "alice", initialize=True):
        pass
    assert (journal_root / m._DB).exists() and (journal_root / m._LOCK).exists()
    assert not (journal_root / m._RECEIPT).exists()
    with pytest.raises(ValueError), m.open_journal(journal_root, "alice", initialize=True):
        pytest.fail("adopted a pre-receipt crash")


def test_constructor_failure_leaves_a_persistent_unknown_fence(journal_root, monkeypatch):
    module = importlib.import_module("ear_llm_gateway.journal")
    monkeypatch.setattr(module, "Journal", Mock(side_effect=ValueError("synthetic")))
    with pytest.raises(ValueError), m.open_journal(journal_root, "alice", initialize=True):
        pass
    assert {p.name for p in journal_root.iterdir()} == {m._LOCK}
    with pytest.raises(ValueError), m.open_journal(journal_root, "alice", initialize=True):
        pass
    assert module.Journal.call_count == 1


@pytest.mark.parametrize("name", [m._DB, *m._SIDECARS, m._LOCK, m._RECEIPT])
@pytest.mark.parametrize("damage", ["mode", "symlink", "hardlink", "fifo"])
def test_existing_private_files_are_never_repaired(journal_root, name, damage):
    root = journal_root
    with m.open_journal(root, "alice", initialize=True):
        pass
    path = root / name
    if not path.exists():
        path.touch(mode=0o600)
    if damage == "mode":
        path.chmod(0o640)
    elif damage == "hardlink":
        os.link(path, root.parent / "outside")
    else:
        path.unlink()
        if damage == "symlink":
            path.symlink_to(root.parent / "missing")
        else:
            os.mkfifo(path, 0o600)
    before = path.lstat()
    with pytest.raises((OSError, ValueError)), m.open_journal(root, "alice"):
        pass
    assert path.lstat() == before


@pytest.mark.parametrize("name", ["gateway.sqlite3", "journal.sqlite3-wal", "unexpected.json"])
def test_first_run_requires_empty_directory(journal_root, name):
    path = journal_root / name
    path.touch(mode=0o600)
    with pytest.raises(ValueError), m.open_journal(journal_root, "alice", initialize=True):
        pass
    assert set(p.name for p in journal_root.iterdir()) == {name}


def test_stock_preexisting_writer_excludes_wrapper(journal_root):
    root = journal_root
    with m.open_journal(root, "alice", initialize=True):
        pass
    with (
        closing(Journal(str(root / m._DB))),
        pytest.raises(ValueError, match="journal_already_owned"),
        m.open_journal(root, "alice"),
    ):
        pass


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("subject", "bob"),
        ("storage_token", "bad"),
        ("storage_url", "http://127.0.0.1:018001"),
        ("storage_url", "http://example.com:18001"),
        ("storage_url", "http://user:password@127.0.0.1:18001"),
        ("gateway_port", True),
        ("gateway_port", 18001),
        ("approved_base_urls", []),
        ("account_models_disabled", True),  # Cannot keep approved providers in disabled mode.
        ("account_models_disabled", "false"),
        ("approved_base_urls", ["http://synthetic.example"]),
        ("extra", "bad"),
    ],
)
def test_writer_config_is_exact_private_and_bound(tmp_path, field, value):
    doc = config()
    doc[field] = value
    dump(tmp_path / "writer.json", doc)
    with m._directory(tmp_path) as fd, pytest.raises(ValueError):
        m._writer_config(fd, "alice")


@pytest.fixture
def cli_process_state(monkeypatch):
    # CLI process hygiene must not change pytest's umask, PG environment or
    # HTTP log levels. Keep actual umask/setLevel calls and restore on failure.
    monkeypatch.setattr(m, "os", SimpleNamespace(**(vars(os) | {"environ": dict(os.environ)})))
    previous_mask = os.umask(0o077)
    os.umask(previous_mask)
    levels = {name: logging.getLogger(name).level for name in ("httpx", "httpcore")}
    try:
        yield
    finally:
        os.umask(previous_mask)
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)


@pytest.mark.usefixtures("cli_process_state")
def test_writer_valid_and_redacted_errors(tmp_path, capsys, monkeypatch):
    dump(tmp_path / "writer.json", config())
    with m._directory(tmp_path) as fd:
        assert m._writer_config(fd, "alice") == config()
    for args in (
        ["relative"],
        ["host", "relative"],
        ["gateway", "alice", "s" * 43],
        ["gateway", "../alice"],
        [str(tmp_path / ".." / "lane")],
    ):
        assert m.main(args) == 1
        assert capsys.readouterr().err == "mapped services unavailable\n"

    async def fail(subject, **kwargs):
        raise ValueError("s" * 43)

    monkeypatch.setattr(m, "_controlled_gateway", fail)
    assert m.main(["gateway", "alice"]) == 1
    assert capsys.readouterr().err == "mapped services unavailable\n"


@pytest.fixture
def gateway_runtime(tmp_path, monkeypatch):
    root = tmp_path / "mapped"
    root.mkdir(mode=0o700)
    for name in ("profile", "writer", "journal"):
        (root / name).mkdir(mode=0o700)
    dump(root / "writer" / "writer.json", config())
    dump(
        root / "profile" / "profile.json",
        {
            "base_url": "https://synthetic.example/v1",
            "api_key": "synthetic-key",
            "model": "synthetic-model",
            "revision": 1,
        },
    )
    state = SimpleNamespace(
        root=root,
        events=[],
        batches=[],
        servers=[],
        stop=None,
        hook=None,
        constructor_hook=None,
        initialize=True,
        journal=None,
        gateway=None,
        store=MemoryStorage(),
        provider=None,
        tick=None,
        frames=[],
        accepting=1,
        serving=True,
    )
    state.writer = state.store.client("llm_gateway")

    @contextmanager
    def roots():
        with m._directory(root / "writer") as fd:
            yield root / "profile" / "profile.json", root / "journal", fd

    monkeypatch.setattr(m, "_mapped_roots", roots)

    @contextmanager
    def listener(port):
        assert port == 18002
        state.events.append("bind")

        def getsockopt(level, option):
            assert (level, option) == (m.socket.SOL_SOCKET, m.socket.SO_ACCEPTCONN)
            assert "listen" in state.events
            return state.accepting

        yield SimpleNamespace(getsockopt=getsockopt)
        state.events.append("socket_close")

    monkeypatch.setattr(m, "_listen", listener)

    @contextmanager
    def remote(token, url, **kwargs):
        assert token == config()["storage_token"] and url == config()["storage_url"]
        assert kwargs["module"] == "llm_gateway"
        state.events.append("writer_open")
        try:
            yield state.writer
        finally:
            state.events.append("writer_close")

    monkeypatch.setattr(
        importlib.import_module("ear_storage_client.remote"), "RemoteStorageClient", remote
    )

    original_journal = m.open_journal

    @contextmanager
    def journal(path, subject, *, initialize=False):
        with original_journal(path, subject, initialize=initialize) as value:
            state.journal = value
            try:
                yield value
            finally:
                state.events.append("journal_close")

    monkeypatch.setattr(m, "open_journal", journal)

    def gateway(**kwargs):
        if state.constructor_hook:
            state.constructor_hook()
        assert threading.get_ident() != state.loop_thread
        state.provider = kwargs["provider"]
        state.gateway = value = Gateway(**kwargs)
        original = value.recover_batch

        def recover(*, limit):
            assert threading.get_ident() != state.loop_thread
            assert not state.servers and "writer_close" not in state.events
            state.events.append("recover_start")
            if state.hook:
                state.hook()
            result = original(limit=limit)
            state.batches.append(result)
            state.events.append("recover_done")
            return result

        monkeypatch.setattr(value, "recover_batch", recover)
        return value

    monkeypatch.setattr(importlib.import_module("ear_llm_gateway"), "Gateway", gateway)

    class Server:
        def __init__(self, cfg):
            assert cfg.workers == 1 and cfg.timeout_graceful_shutdown is None
            assert not cfg.access_log and not cfg.proxy_headers
            self.started = self.should_exit = False
            self.servers = [
                SimpleNamespace(
                    is_serving=lambda: state.serving and self.started,
                    close=lambda: state.events.append("listener_closed"),
                )
            ]
            state.servers.append(self)

        async def serve(self, *, sockets):
            assert state.journal.pending_ids() == []
            state.events.append("listen")
            self.started = True
            if state.tick:
                await state.tick()
            else:
                state.stop.set()
            while not self.should_exit:
                await asyncio.sleep(0.001)
            state.events.append("server_drained")

    monkeypatch.setattr(m, "_Server", Server)
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))

    def private_write(fd, raw):
        if fd != 1:
            return os.write(fd, raw)
        assert len(raw) <= 512 and raw.endswith(b"\n")
        assert state.servers[0].started and "listen" in state.events
        assert state.batches[-1].processed == 0
        assert "writer_close" not in state.events and "journal_close" not in state.events
        assert config()["storage_token"].encode() not in raw
        assert b"synthetic-key" not in raw and b"https://" not in raw
        state.frames.append(raw)
        state.events.append("private_ready")
        return len(raw)

    monkeypatch.setattr(m.os, "write", private_write)

    async def run():
        state.loop_thread = threading.get_ident()
        state.stop = asyncio.Event()
        await m.serve_gateway("alice", initialize=state.initialize, stopping=state.stop)

    state.run = run
    return state


def seed(state, count, *, conflicts=0, active=False):
    now = datetime.now(UTC)
    record = LLMCallRecord(
        caller_module="extraction",
        purpose="synthetic",
        model="synthetic",
        root_feedback_id="system",
        depth=0,
        started_at=now,
        ended_at=now,
        status="failed",
        error_code="provider_outcome_unknown",
    )
    ids = sorted(new_id() for _ in range(count))
    with m.open_journal(state.root / "journal", "alice", initialize=True) as journal:
        for i, call_id in enumerate(ids):
            journal.reserve(call_id, record, global_rpm=1000, caller_rpm=1000)
            if not active:
                journal.pending(call_id, record)
            if i < conflicts:
                state.store.client("extraction").write(
                    [PutSystemRecord("extraction_run", call_id, {})], Context.system()
                ).check()
    state.events.clear()  # Seeding is outside the supervised lifecycle.
    return ids


@pytest.mark.parametrize(
    "count,conflicts,active", [(0, 0, False), (205, 0, False), (101, 100, False), (1, 0, True)]
)
def test_real_stock_recovery_before_listen(gateway_runtime, count, conflicts, active):
    state = gateway_runtime
    ids = seed(state, count, conflicts=conflicts, active=active)
    state.initialize = False  # The regular restart path never grants initialization.

    async def wait_proof():
        while not state.frames and not state.stop.is_set():
            await asyncio.sleep(0.001)
        state.stop.set()

    state.tick = wait_proof
    asyncio.run(state.run())
    assert len(state.frames) == 1
    frame = json.loads(state.frames[0])
    receipt = json.loads((state.root / "journal" / m._RECEIPT).read_bytes())
    assert frame == {
        "version": 1,
        "subject": "alice",
        "pid": os.getpid(),
        "journal_device": receipt["database"][0],
        "journal_inode": receipt["database"][1],
    }
    assert state.events.index("private_ready") > state.events.index("listen")
    assert state.events.index("private_ready") < state.events.index("server_drained")
    assert sum(b.processed for b in state.batches) == count
    assert sum(b.quarantined for b in state.batches) == conflicts
    assert state.batches[-1].processed == 0
    assert state.events.index("bind") < state.events.index("recover_start")
    assert state.events.index("listen") > max(
        i for i, e in enumerate(state.events) if e == "recover_done"
    )
    assert state.events.index("server_drained") < state.events.index("writer_close")
    assert state.events.index("writer_close") < state.events.index("journal_close")
    with m.open_journal(state.root / "journal", "alice", initialize=True) as journal:
        for index, call_id in enumerate(ids):
            assert journal.get(call_id, "extraction")["phase"] == (
                "quarantined" if index < conflicts else "saved"
            )


def test_recovery_failure_never_listens(gateway_runtime, monkeypatch):
    state = gateway_runtime
    seed(state, 1)
    monkeypatch.setattr(state.writer, "write", Mock(side_effect=RuntimeError("synthetic")))
    with pytest.raises(GatewayError):
        asyncio.run(state.run())
    assert "listen" not in state.events and state.frames == []
    assert "writer_close" in state.events and "journal_close" in state.events
    with m.open_journal(state.root / "journal", "alice", initialize=True) as journal:
        assert len(journal.pending_ids()) == 1


@pytest.mark.parametrize("phase", ["constructor", "recovery", "request"])
@pytest.mark.parametrize("cancel", [False, True])
def test_stop_never_abandons_live_work(gateway_runtime, phase, cancel):
    state = gateway_runtime
    seed(state, 101)
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        assert release.wait(5)
        assert "writer_close" not in state.events and "journal_close" not in state.events
        state.events.append("write_finished")

    if phase == "constructor":
        state.constructor_hook = block
    elif phase == "recovery":
        state.hook = block
    else:

        async def request():
            # A synthetic admitted request with the same to_thread semantics as
            # a sync ASGI handler; server shutdown must drain it without timeout.
            await asyncio.to_thread(block)

        state.tick = request

    async def scenario():
        task = asyncio.create_task(state.run())
        try:
            async with asyncio.timeout(3):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            if cancel:
                task.cancel()
                await asyncio.sleep(0.01)
                task.cancel()  # Repeated cancellation must also drain.
            else:
                state.stop.set()
            await asyncio.sleep(0.03)
            assert not task.done() and "journal_close" not in state.events
            with (
                pytest.raises((ValueError, BlockingIOError)),
                m.open_journal(state.root / "journal", "alice"),
            ):
                pass
        finally:
            release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    asyncio.run(scenario())
    assert state.events.index("write_finished") < state.events.index("writer_close")
    if phase != "request":
        assert "listen" not in state.events


@pytest.mark.parametrize("loopback", [None, False, True])
@pytest.mark.parametrize("cancel", [False, True])
def test_host_storage_and_stock_relay_only(tmp_path, monkeypatch, loopback, cancel):
    root = tmp_path / "alice"
    root.mkdir(mode=0o700)
    lane = SimpleNamespace(root=root, plan=SimpleNamespace(subject="alice", storage_port=18001))
    events, documents, servers = [], [], []

    def document(path):
        documents.append(path.relative_to(root).as_posix())
        return {
            "services.json": {"dsn": "synthetic", "recording_profile": "synthetic"},
            "identities/recording.json": {"id": "synthetic-publisher"},
        }[documents[-1]]

    monkeypatch.setattr("provision_accounts.read_document", document)
    monkeypatch.setattr("provision_local.relay_config", lambda lane: "synthetic-broker")
    policy, health, service, store = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr("ear_storage.recording_publish.RecordingPublishPolicy", policy)
    monkeypatch.setattr("ear_storage.health.HealthProbe", health)
    monkeypatch.setattr("ear_storage.StorageService", service)
    monkeypatch.setattr("ear_storage.relay.RelayStore", store)
    monkeypatch.setattr("ear_storage.http.create_app", lambda s, **k: "storage")
    monkeypatch.setattr(m, "socket_http_protocol", lambda peers: ("peer_checked", peers))

    def listen(port):
        assert port == 18001
        events.append("loopback_bind")
        return nullcontext("loopback")

    monkeypatch.setattr(m, "_listen", listen)

    class Server:
        def __init__(self, cfg):
            assert cfg.app == "storage"
            assert cfg.http == (
                ("peer_checked", {"synthetic.sock": 110000}) if loopback is not None else "auto"
            )
            self.started = self.should_exit = False
            servers.append(self)

        async def serve(self, *, sockets):
            expected = (["uds"] if loopback is not None else []) + (
                ["loopback"] if loopback is not False else []
            )
            assert sockets == expected
            self.started = True
            while not self.should_exit:
                await asyncio.sleep(0.001)
            events.append("storage_drained")

    monkeypatch.setattr(m, "_Server", Server)
    stop = asyncio.Event()
    entered, release = threading.Event(), threading.Event()

    def write():
        entered.set()
        assert release.wait(5)
        events.append("relay_write_finished")

    async def relay(s, *, once):
        assert s is store.return_value and once is True
        await asyncio.to_thread(write)
        return SimpleNamespace(delivered=1)

    monkeypatch.setattr("ear_storage.relay.run_relay", relay)
    spec = None
    if loopback is not None:
        spec = SimpleNamespace(
            storage_loopback=loopback,
            listen=lambda subject: nullcontext(
                SimpleNamespace(sock="uds", address="synthetic.sock", peer_uid=110000)
            ),
        )

    async def scenario():
        task = asyncio.create_task(
            m.serve(cast(Lane, lane), storage_socket=cast(m.SocketSpec | None, spec), stopping=stop)
        )
        try:
            async with asyncio.timeout(3):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            if cancel:
                task.cancel()
            else:
                stop.set()
            await asyncio.sleep(0.03)
            assert not task.done()
        finally:
            release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task

    asyncio.run(scenario())
    assert documents == ["services.json", "identities/recording.json"]
    policy.assert_called_once_with("synthetic-publisher", "synthetic")
    health.assert_called_once_with("synthetic", "synthetic-broker")
    service.assert_called_once_with(
        "synthetic", relay_config="synthetic-broker", recording_publish_policy=policy.return_value
    )
    assert events[-1] == "relay_write_finished"
    assert all(s.should_exit for s in servers)


@pytest.mark.parametrize("disabled", [False, True])
def test_stock_gateway_respects_lane_model_policy(gateway_runtime, disabled):
    state = gateway_runtime
    if disabled:
        # A valid existing private profile must not authorize a call under the new policy.
        dump(
            state.root / "writer" / "writer.json",
            config() | {"account_models_disabled": True, "approved_base_urls": []},
        )
    asyncio.run(state.run())
    # Resolve only; no provider completion or outbound request.
    call = CallRequest(
        call_id=new_id(),
        module="extraction",
        purpose="synthetic",
        model="default",
        root_feedback_id="system",
        depth=0,
        data={"text": "synthetic"},
    )
    if disabled:
        with pytest.raises(GatewayError) as exc:
            state.provider.prepare_call(call, timeout=1)
        assert (exc.value.status, exc.value.code) == (503, "account_model_unavailable")
    else:
        assert isinstance(state.provider, AccountProfileProvider)
        assert state.provider.prepare_call(call, timeout=1).model == "synthetic-model"


def test_launcher_journal_proc_fd_contract_is_explicit(journal_root, monkeypatch):
    source = (HERE / "octopus_mapped_launcher.py").read_text()
    assert '"--pid"' in source and '"--fork"' in source
    assert 'linux.mount("proc", target, "proc"' in source
    assert '"subset=pid"' in source
    # Observe the actual mapped launcher's SQLite open, not a substring of
    # Journal.__init__. The proc-less portable subclass must not affect this path.
    sqlite = importlib.import_module("sqlite3")
    connect = sqlite.connect
    opened = []

    def recording_connect(database, *args, **kwargs):
        path = Path(database)
        assert path.parent.parent == Path("/proc/self/fd")
        assert path.parent.name.isdecimal() and path.name == m._DB
        assert path.parent.samefile(journal_root) and path.samefile(journal_root / m._DB)
        opened.append(path)
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite, "connect", recording_connect)
    with m.open_journal(journal_root, "alice", initialize=True):
        assert len(opened) == 1
    assert "private PID namespace" in (m.__doc__ or "")


def test_default_resume_rejects_even_wholly_empty_state(journal_root):
    with pytest.raises(ValueError), m.open_journal(journal_root, "alice"):
        pass
    assert list(journal_root.iterdir()) == []
    with m.open_journal(journal_root, "alice", initialize=True):
        pass
    for path in journal_root.iterdir():
        path.unlink()  # Synthetic loss of ALL evidence, not an operator repair.
    with pytest.raises(ValueError), m.open_journal(journal_root, "alice"):
        pass
    assert list(journal_root.iterdir()) == []


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "uid",
        "gid",
        "groups",
        "profile_rw",
        "writer_rw",
        "journal_ro",
        "owner",
        "mode",
        "alias",
    ],
)
def test_mapped_fixed_roots_posture(monkeypatch, case):
    import stat

    # Do not replace the process-global os module used by pytest's capture.
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))
    opened = []

    @contextmanager
    def directory(path, **kwargs):
        opened.append(path)
        yield {"profile": 10, "journal": 11, "writer": 12}[path.name]

    monkeypatch.setattr(m, "_directory", directory)
    monkeypatch.setattr(m.os, "getresuid", lambda: (0,) * 3 if case == "uid" else (10001,) * 3)
    monkeypatch.setattr(m.os, "getresgid", lambda: (0,) * 3 if case == "gid" else (10001,) * 3)
    monkeypatch.setattr(m.os, "geteuid", lambda: 10001)
    monkeypatch.setattr(m.os, "getegid", lambda: 10001)
    monkeypatch.setattr(m.os, "getgroups", lambda: [42] if case == "groups" else [])

    def info(fd):
        return SimpleNamespace(
            st_mode=stat.S_IFDIR | (0o755 if case == "mode" else 0o700),
            st_uid=0 if case == "owner" else 10001,
            st_gid=10001,
            st_dev=1,
            st_ino=10 if case == "alias" else fd,
        )

    monkeypatch.setattr(m.os, "fstat", info)

    def vfs(fd):
        ro = fd != 11
        if case == {10: "profile_rw", 11: "journal_ro", 12: "writer_rw"}[fd]:
            ro = not ro
        return SimpleNamespace(f_flag=os.ST_RDONLY if ro else 0)

    monkeypatch.setattr(m.os, "fstatvfs", vfs)
    if case == "ok":
        with m._mapped_roots() as roots:
            assert roots == (Path("/ear-c32/profile/profile.json"), Path("/ear-c32/journal"), 12)
        assert opened == [Path("/ear-c32") / name for name in ("profile", "journal", "writer")]
    else:
        with pytest.raises(ValueError), m._mapped_roots():
            pass


def test_incompatible_proc_view_does_not_burn_initial_journal(gateway_runtime, monkeypatch):
    state = gateway_runtime
    original = m.os.stat

    def no_proc(path, *args, **kwargs):
        if str(path).startswith("/proc/self/fd/"):
            raise FileNotFoundError("synthetic missing proc fd")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(m.os, "stat", no_proc)
    with pytest.raises(FileNotFoundError):
        asyncio.run(state.run())
    assert list((state.root / "journal").iterdir()) == []
    assert state.events == [] and not state.servers


def test_old_gateway_port_blocks_before_any_journal_write(gateway_runtime, monkeypatch):
    state = gateway_runtime
    monkeypatch.setattr(m, "_listen", Mock(side_effect=OSError("synthetic port in use")))
    with pytest.raises(OSError):
        asyncio.run(state.run())
    assert list((state.root / "journal").iterdir()) == []
    assert state.events == []
    assert state.frames == []


def test_signal_callbacks_only_request_stop_and_restore(monkeypatch):
    callbacks, removed = {}, []
    monkeypatch.setattr(m, "signal", SimpleNamespace(**vars(m.signal)))
    restore = Mock()
    monkeypatch.setattr(m.signal, "signal", restore)

    async def scenario():
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", callbacks.__setitem__)
        monkeypatch.setattr(loop, "remove_signal_handler", removed.append)
        with m._stop_event(None) as event:
            assert not event.is_set()
            callbacks[m.signal.SIGTERM]()
            assert event.is_set()
            callbacks[m.signal.SIGINT]()

    asyncio.run(scenario())
    assert set(removed) == {m.signal.SIGTERM, m.signal.SIGINT}
    assert restore.call_count == 2


@pytest.mark.usefixtures("cli_process_state")
def test_host_cli_is_a_distinct_fixed_service_argv(tmp_path, monkeypatch):
    root = tmp_path / "alice"
    root.mkdir(mode=0o700)
    plan = Plan(
        subject="alice",
        claim="a" * 24,
        fingerprint="b" * 64,
        binding_token="c" * 43,
        pg_password="d" * 43,
        nats_token="e" * 43,
        storage_port=18001,
        gateway_port=18002,
        nats_port=18003,
    )
    reads, calls = [], []

    def document(path):
        reads.append(path.name)
        return plan.model_dump() if path.name == "plan.json" else None

    async def serve(lane, *, storage_socket):
        calls.append(lane)
        assert storage_socket is None

    monkeypatch.setattr("provision_accounts.read_document", document)
    monkeypatch.setattr(m, "serve", serve)
    for argv in ([str(root)], ["host", str(root)]):
        assert m.main(argv) == 0
    assert reads == ["plan.json", "storage-socket.json"] * 2
    assert calls == [Lane(plan, root)] * 2


@pytest.mark.usefixtures("cli_process_state")
def test_gateway_cli_requires_explicit_initialization_grant(monkeypatch):
    calls = []

    async def serve(subject, *, initialize):
        calls.append((subject, initialize))

    monkeypatch.setattr(m, "_controlled_gateway", serve)
    assert m.main(["gateway", "alice"]) == 0
    assert m.main(["gateway", "alice", "--initialize"]) == 0
    assert calls == [("alice", False), ("alice", True)]


@pytest.mark.parametrize("conflict", [False, True])
def test_exclusive_bind_never_reuses_or_listens(monkeypatch, conflict):
    sock = Mock()
    if conflict:
        sock.bind.side_effect = OSError("synthetic old listener")
    module = SimpleNamespace(**vars(m.socket))
    module.socket = Mock(return_value=sock)
    monkeypatch.setattr(m, "socket", module)
    if conflict:
        with pytest.raises(OSError):
            EXCLUSIVE_BIND(18002)
        sock.close.assert_called_once()
    else:
        assert EXCLUSIVE_BIND(18002) is sock
    sock.bind.assert_called_once_with(("127.0.0.1", 18002))
    sock.setsockopt.assert_not_called()
    sock.listen.assert_not_called()


@pytest.mark.parametrize("damage", ["not-listening", "not-serving", "receipt", "database"])
def test_started_flag_alone_or_changed_journal_never_emits_private_ready(gateway_runtime, damage):
    state = gateway_runtime
    seed(state, 1)
    if damage == "not-listening":
        state.accepting = 0
    elif damage == "not-serving":
        state.serving = False

    async def tick():
        assert state.servers[0].started
        if damage == "receipt":
            path = state.root / "journal" / m._RECEIPT
            data = json.loads(path.read_bytes())
            data["database"][1] += 1
            dump(path, data)
        elif damage == "database":
            path = state.root / "journal" / m._DB
            path.rename(path.with_name("retained.sqlite3"))
            dump(path, {})
        while not state.stop.is_set():
            await asyncio.sleep(0.001)

    state.tick = tick
    with pytest.raises((ValueError, GatewayError)):
        asyncio.run(state.run())
    assert state.frames == []
    assert "server_drained" in state.events
    assert state.events.index("server_drained") < state.events.index("journal_close")


def test_server_exiting_before_started_has_no_ready_frame():
    events = []

    class Server:
        started = should_exit = False

        async def serve(self, **kwargs):
            events.append("bind-failed")

    async def scenario():
        with pytest.raises(RuntimeError):
            await m._supervise(
                cast(m._Server, Server()),
                [],
                asyncio.Event(),
                on_ready=lambda: events.append("ready"),
            )

    asyncio.run(scenario())
    assert events == ["bind-failed"]


def test_gateway_fence_rejects_new_http_but_never_cancels_admitted_request():
    async def scenario():
        stop, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        accepted, denied = [], []

        async def app(scope, receive, send):
            entered.set()
            await release.wait()  # Already admitted: stop must not interrupt it.
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"done"})

        async def receive():
            pytest.fail("rejected request must not consume a body")

        async def first_send(message):
            accepted.append(message)

        async def next_send(message):
            denied.append(message)

        gate = m._GatewayAdmission(app, stop)
        first = asyncio.create_task(gate({"type": "http"}, receive, first_send))
        await entered.wait()
        stop.set()
        await gate({"type": "http"}, receive, next_send)
        assert denied[0]["status"] == 503
        assert json.loads(denied[1]["body"]) == {"code": "gateway_stopping"}
        assert not first.done() and not accepted
        release.set()
        await first
        assert accepted[0]["status"] == 200

    asyncio.run(scenario())


@pytest.mark.parametrize("close_failure", [False, True])
def test_shutdown_failure_never_skips_drain_or_reports_success(close_failure):
    events = []

    def close():
        if close_failure:
            raise OSError("synthetic listener close failure")

    class Server:
        started = True
        should_exit = False
        servers = (SimpleNamespace(close=close),)

        async def serve(self, **kwargs):
            while not self.should_exit:
                await asyncio.sleep(0)
            await asyncio.sleep(0.01)
            events.append("drained")
            if not close_failure:
                raise OSError("synthetic shutdown failure")

    async def scenario():
        stop = asyncio.Event()
        stop.set()
        with pytest.raises((OSError, RuntimeError)):
            await m._supervise(cast(m._Server, Server()), [], stop, on_ready=lambda: None)
        assert events == ["drained"]

    asyncio.run(scenario())


@pytest.mark.parametrize("listening", [False, True])
@pytest.mark.parametrize("reuse", [False, True])
def test_real_exclusive_bind_rejects_second_owner_before_replay(listening, reuse):
    import errno
    import socket

    with EXCLUSIVE_BIND(0) as owner, socket.socket() as contender:
        port = owner.getsockname()[1]
        assert owner.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) == 0
        assert owner.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT) == 0
        if listening:
            owner.listen()
        if reuse:
            contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        with pytest.raises(OSError) as busy:
            contender.bind(("127.0.0.1", port))
        assert busy.value.errno == errno.EADDRINUSE
        with pytest.raises(OSError) as busy:
            EXCLUSIVE_BIND(port)
        assert busy.value.errno == errno.EADDRINUSE


@pytest.mark.parametrize("reuse", [False, True])
def test_real_exclusive_bind_refuses_existing_live_listener(reuse):
    import errno
    import socket

    with socket.socket() as old:
        old.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, int(reuse))
        old.bind(("127.0.0.1", 0))
        old.listen()
        with pytest.raises(OSError) as busy:
            EXCLUSIVE_BIND(old.getsockname()[1])
        assert busy.value.errno == errno.EADDRINUSE
