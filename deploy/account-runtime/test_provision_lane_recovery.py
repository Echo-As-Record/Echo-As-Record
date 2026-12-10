"""Lane startup audit recovery: synthetic storage/journal, no network or models."""

from __future__ import annotations

import asyncio
import importlib
import signal
import threading
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_contracts import LLMCallRecord, new_id
from ear_llm_gateway import Gateway
from ear_llm_gateway.journal import Journal
from ear_llm_gateway.models import CallRequest, GatewayError
from ear_storage_client import Context, MemoryStorage, PutSystemRecord


@pytest.fixture
def lane_runtime(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    runtime = importlib.import_module("provision_lane")
    root = tmp_path / "lane"
    root.mkdir(mode=0o700)
    state = SimpleNamespace(
        runtime=runtime,
        lane=SimpleNamespace(
            root=root,
            profile_file=root / "unused-profile.json",
            plan=SimpleNamespace(storage_port=18001, gateway_port=18002, storage_url="unused"),
        ),
        path=root / "gateway" / "journal.sqlite3",
        store=MemoryStorage(),
        events=[],
        batches=[],
        journals=[],
        servers=[],
        signals={},
        hook=None,
        gateway=None,
    )
    state.writer = state.store.client("llm_gateway")
    documents = {
        root / "services.json": {
            "dsn": "synthetic-unused",
            "recording_profile": "synthetic",
            "account_models_disabled": True,
            "approved_base_urls": [],
        },
        root / "identities" / "recording.json": {"id": "synthetic"},
        root / "identities" / "llm_gateway.json": {"token": "synthetic-unused"},
    }
    monkeypatch.setattr(runtime, "read_document", documents.__getitem__)
    monkeypatch.setattr(runtime, "relay_config", lambda lane: object())
    monkeypatch.setattr(runtime, "StorageService", lambda *a, **k: object())
    monkeypatch.setattr(runtime, "HealthProbe", lambda *a: object())
    monkeypatch.setattr(runtime, "RecordingPublishPolicy", lambda *a: object())
    monkeypatch.setattr(runtime, "RelayStore", lambda *a: object())
    monkeypatch.setattr(runtime, "storage_app", lambda *a, **k: "storage")
    monkeypatch.setattr(runtime, "gateway_app", lambda gateway: "gateway")
    monkeypatch.setattr(runtime, "_listen", lambda port: nullcontext(object()))

    @contextmanager
    def remote(*args, **kwargs):
        state.events.append("writer_open")
        try:
            yield state.writer
        finally:
            state.events.append("writer_close")

    monkeypatch.setattr(runtime, "RemoteStorageClient", remote)

    def journal(path):
        assert path == str(state.path)
        value = Journal(path)
        state.journals.append(value)
        original_close = value.close

        def close():
            state.events.append("journal_close")
            original_close()

        monkeypatch.setattr(value, "close", close)
        return value

    monkeypatch.setattr(runtime, "Journal", journal)

    def gateway(**kwargs):
        state.gateway = value = Gateway(**kwargs)
        original_recover = value.recover_batch

        def recover(*, limit):
            assert threading.get_ident() != state.loop_thread
            assert state.servers[0].started and not state.servers[0].should_exit
            assert "journal_close" not in state.events and "writer_close" not in state.events
            state.events.append("recover_start")
            if state.hook is not None:
                state.hook()
            result = original_recover(limit=limit)
            state.batches.append(result)
            state.events.append("recover_done")
            return result

        monkeypatch.setattr(value, "recover_batch", recover)
        return value

    monkeypatch.setattr(runtime, "Gateway", gateway)

    class Server:
        def __init__(self, config):
            self.name = config.app
            self.started = self.should_exit = False
            state.servers.append(self)

        async def serve(self, *, sockets):
            self.started = True
            state.events.append(self.name + "_listen")
            if self.name == "gateway":
                assert state.gateway.journal.pending_ids() == []
                asyncio.get_running_loop().call_soon(state.signals[signal.SIGTERM])
            try:
                while not self.should_exit:
                    await asyncio.sleep(0.001)
            finally:
                state.events.append(self.name + "_stop")

    monkeypatch.setattr(runtime, "_Server", Server)

    async def relay(store):
        try:
            await asyncio.Future()
        finally:
            state.events.append("relay_stop")

    monkeypatch.setattr(runtime, "run_relay", relay)

    async def run():
        loop = asyncio.get_running_loop()
        state.loop_thread = threading.get_ident()
        state.loop = loop
        monkeypatch.setattr(loop, "add_signal_handler", state.signals.__setitem__)
        await runtime.serve(state.lane)

    state.run = run
    yield state
    assert all(server.should_exit for server in state.servers)


def seed(state, count, *, conflicts=0, active=False):
    now = datetime.now(UTC)
    record = LLMCallRecord(
        caller_module="extraction",
        purpose="synthetic_recovery",
        model="synthetic",
        root_feedback_id="system",
        depth=0,
        started_at=now,
        ended_at=now,
        status="failed",
        error_code="provider_outcome_unknown",
    )
    ids = sorted(new_id() for _ in range(count))
    before = {}
    with closing(Journal(str(state.path))) as journal:
        for index, call_id in enumerate(ids):
            journal.reserve(call_id, record, global_rpm=1000, caller_rpm=1000)
            if not active:
                journal.pending(call_id, record)
            before[call_id] = journal.get(call_id, "extraction")
            if index < conflicts:
                state.store.client("extraction").write(
                    [PutSystemRecord("extraction_run", call_id, {})], Context.system()
                ).check()
    return before


def assert_closed(state):
    assert len(state.journals) == 1
    assert state.events.index("storage_stop") < state.events.index("journal_close")
    assert state.events.index("journal_close") < state.events.index("writer_close")
    # The same persistent file is reusable only after the lane releases its flock.
    with closing(Journal(str(state.path))):
        pass


@pytest.mark.parametrize("count", [0, 1, 205])
def test_drains_all_batches_before_gateway_listens(lane_runtime, count):
    state = lane_runtime
    before = seed(state, count)
    asyncio.run(asyncio.wait_for(state.run(), timeout=10))
    assert [batch.processed for batch in state.batches] == (
        [100] * (count // 100) + ([count % 100] if count % 100 else []) + [0]
    )
    assert state.events.index("gateway_listen") > max(
        i for i, event in enumerate(state.events) if event == "recover_done"
    )
    assert_closed(state)
    with closing(Journal(str(state.path))) as journal:
        for call_id, original in before.items():
            assert journal.get(call_id, "extraction") == {**original, "phase": "saved"}
            assert state.writer.get_system_record(call_id).data_type == "llm_call"


def test_stock_lane_has_no_provider_fallback(lane_runtime, monkeypatch):
    state = lane_runtime
    untouched = Mock(side_effect=AssertionError("disabled models must not consult a profile"))
    monkeypatch.setattr("ear_llm_gateway.account_profile._read_profile", untouched)
    call = CallRequest(
        call_id=new_id(),
        module="extraction",
        purpose="synthetic",
        model="default",
        root_feedback_id="system",
        depth=0,
        data={"text": "synthetic"},
    )

    def check():
        state.gateway.callers = lambda token: nullcontext(state.store.client("extraction"))
        with pytest.raises(GatewayError) as error:
            state.gateway.complete("synthetic", call)
        assert (error.value.status, error.value.code) == (503, "account_model_unavailable")
        assert state.gateway.journal.get(call.call_id, "extraction") is None

    state.hook = check
    asyncio.run(asyncio.wait_for(state.run(), timeout=10))
    assert "gateway_listen" in state.events
    untouched.assert_not_called()


def test_full_quarantine_batch_does_not_hide_following_audit(lane_runtime):
    state = lane_runtime
    before = seed(state, 101, conflicts=100)
    asyncio.run(asyncio.wait_for(state.run(), timeout=10))
    assert [(b.processed, b.saved, b.quarantined) for b in state.batches] == [
        (100, 0, 100),
        (1, 1, 0),
        (0, 0, 0),
    ]
    assert_closed(state)
    with closing(Journal(str(state.path))) as journal:
        for index, (call_id, original) in enumerate(before.items()):
            phase = "quarantined" if index < 100 else "saved"
            assert journal.get(call_id, "extraction") == {**original, "phase": phase}


def test_restart_recovers_active_as_unknown_without_provider(lane_runtime):
    state = lane_runtime
    before = seed(state, 1, active=True)
    asyncio.run(asyncio.wait_for(state.run(), timeout=10))
    assert_closed(state)
    with closing(Journal(str(state.path))) as journal:
        for call_id, original in before.items():
            row = journal.get(call_id, "extraction")
            assert row["phase"] == "saved" and row["request_id"] == original["request_id"]
            audit = LLMCallRecord.model_validate_json(row["record"])
            assert audit.status == "failed" and audit.error_code == "provider_outcome_unknown"


def test_recovery_failure_keeps_pending_and_never_listens(lane_runtime, monkeypatch):
    state = lane_runtime
    before = seed(state, 1)
    monkeypatch.setattr(
        state.writer, "write", Mock(side_effect=RuntimeError("synthetic storage unavailable"))
    )
    with pytest.raises(GatewayError) as error:
        asyncio.run(asyncio.wait_for(state.run(), timeout=10))
    assert error.value.code == "record_pending"
    assert "gateway_listen" not in state.events and "relay_stop" not in state.events
    assert_closed(state)
    with closing(Journal(str(state.path))) as journal:
        for call_id, original in before.items():
            assert journal.get(call_id, "extraction") == original


@pytest.mark.parametrize("stop", ["sigterm", "sigint", "cancel", "storage_exit"])
def test_stop_joins_recovery_before_closing_resources(lane_runtime, stop):
    state = lane_runtime
    seed(state, 101)
    entered = threading.Event()
    release = threading.Event()

    def block():
        # While recovery is in flight its existing journal is the only owner.
        with (
            pytest.raises(ValueError, match="journal_already_owned"),
            closing(Journal(str(state.path))),
        ):
            pass
        entered.set()
        assert release.wait(5), "test did not release recovery"

    state.hook = block

    async def scenario():
        task = asyncio.create_task(state.run())
        try:
            async with asyncio.timeout(3):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
            if stop == "cancel":
                task.cancel()
            elif stop == "storage_exit":
                state.servers[0].should_exit = True
            else:
                state.signals[signal.SIGTERM if stop == "sigterm" else signal.SIGINT]()
            await asyncio.sleep(0.03)
            assert not task.done()
            assert "journal_close" not in state.events and "writer_close" not in state.events
            if stop != "storage_exit":
                assert not state.servers[0].should_exit
        finally:
            release.set()
        if stop == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        elif stop == "storage_exit":
            with pytest.raises(RuntimeError, match="storage listener unavailable"):
                await task
        else:
            await task
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))
    assert [batch.processed for batch in state.batches] == [100]
    assert "gateway_listen" not in state.events
    assert state.events.index("recover_done") < state.events.index("journal_close")
    assert_closed(state)
    with closing(Journal(str(state.path))) as journal:
        assert len(journal.pending_ids()) == 1
