from __future__ import annotations

import json
import os
import select
import sqlite3
import stat
import subprocess
import sys
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from ear_module_sdk import ModuleInteractions
from ear_module_sdk.interactions import (
    InteractionCapacity,
    InteractionConflict,
    InteractionNotFound,
    InteractionUnavailable,
)

V4 = "e417af1b-27b8-411a-8533-a0b80264bb40"
V7 = "019ab8a0-1972-7535-adfc-9807424f1583"
DB = "interactions.sqlite3"


@pytest.fixture
def directory(tmp_path: Path) -> Path:
    path = tmp_path.resolve() / "binding"
    path.mkdir(mode=0o700)
    return path


def test_durable_settings_cas_and_defaults_drift(directory: Path) -> None:
    api = ModuleInteractions(directory)
    assert not list(directory.iterdir())
    with pytest.raises(InteractionUnavailable, match=r"^store_unavailable$"):
        api.settings()
    assert not list(directory.iterdir())
    defaults = {"enabled": True, "sample": [1, "示例"]}
    api.initialize(defaults)
    assert api.settings() == {"revision": 1, "values": defaults}
    assert api.update_settings(1, {"sample": [1, "示例"], "enabled": True}) == api.settings()
    values = defaults | {"enabled": False}
    assert api.update_settings(1, values) == {"revision": 2, "values": values}

    restarted = ModuleInteractions(directory)
    restarted.initialize(defaults)
    with pytest.raises(InteractionConflict, match=r"^defaults_mismatch$"):
        restarted.initialize(values)
    with pytest.raises(InteractionConflict) as caught:
        restarted.update_settings(1, values)  # A stale no-op still fails CAS.
    assert caught.value.code == str(caught.value) == "revision_mismatch"
    snapshot = restarted.settings()
    assert snapshot == {"revision": 2, "values": values}
    snapshot["values"].clear()
    assert api.settings() == {"revision": 2, "values": values}
    assert {p.name: stat.S_IMODE(p.stat().st_mode) for p in directory.iterdir()} == {
        DB: 0o600,
        "worker.lock": 0o600,
    }


def test_competing_initializers_and_cas_have_one_winner(directory: Path) -> None:
    ready = Barrier(2, timeout=5)
    update = Barrier(2, timeout=5)

    def writer(value: int) -> str:
        session = ModuleInteractions(directory)
        ready.wait()
        session.initialize({"value": 0})
        revision = session.settings()["revision"]
        update.wait()
        try:
            session.update_settings(revision, {"value": value})
        except InteractionConflict as exc:
            return exc.code
        return "saved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(writer, [1, 2])) == ["revision_mismatch", "saved"]
    assert ModuleInteractions(directory).settings()["revision"] == 2


def test_jobs_replay_through_restart_and_use_claim_time_settings(directory: Path) -> None:
    api = ModuleInteractions(directory)
    api.initialize({"option": "initial"})
    private = {"private": ["synthetic"], "extra": True}
    queued = {"request_id": V4, "state": "queued"}
    assert api.submit(V4, private) == queued
    assert api.submit(V4, {"extra": True, "private": ["synthetic"]}) == queued
    with pytest.raises(InteractionConflict, match=r"^request_id_conflict$"):
        api.submit(V4, private | {"extra": 1})
    api.submit(V7, {})
    api.update_settings(1, {"option": "at claim"})

    worker = ModuleInteractions(directory)

    def handler(request_id: str, payload: dict, snapshot: dict) -> dict:
        assert (request_id, payload) == (V4, private)
        assert snapshot == {"revision": 2, "values": {"option": "at claim"}}
        assert api.job(V4) == {"request_id": V4, "state": "processing"}
        assert api.submit(V4, private)["state"] == "processing"
        api.update_settings(2, {"option": "after claim"})
        assert snapshot["values"]["option"] == "at claim"
        return {"accepted": True}

    finished = {"request_id": V4, "state": "succeeded", "result": {"accepted": True}}
    assert worker.run_once(handler) == finished
    restarted = ModuleInteractions(directory)
    assert restarted.job(V4) == restarted.submit(V4, private) == finished
    with pytest.raises(InteractionConflict, match=r"^request_id_conflict$"):
        restarted.submit(V4, {})
    assert restarted.jobs() == [
        {"request_id": V7, "state": "queued"},
        {"request_id": V4, "state": "succeeded"},
    ]
    assert restarted.run_once(lambda *_: {}) == {
        "request_id": V7,
        "state": "succeeded",
        "result": {},
    }
    assert restarted.run_once(lambda *_: pytest.fail("duplicate execution")) is None


def test_independent_binding_scopes(directory: Path) -> None:
    other = directory.with_name("other")
    other.mkdir(mode=0o700)
    one, two = ModuleInteractions(directory), ModuleInteractions(other)
    one.initialize({"value": 1})
    two.initialize({"value": 2})
    one.submit(V4, {"task": 1})
    with pytest.raises(InteractionNotFound, match=r"^job_not_found$"):
        two.job(V4)
    two.submit(V4, {"task": 2})

    def first_handler(*_: Any) -> dict:
        assert two.run_once(lambda _, payload, settings: payload | settings["values"]) == {
            "request_id": V4,
            "state": "succeeded",
            "result": {"task": 2, "value": 2},
        }
        return {"ok": True}

    assert one.run_once(first_handler) == {
        "request_id": V4,
        "state": "succeeded",
        "result": {"ok": True},
    }
    assert one.settings()["values"] != two.settings()["values"]


@pytest.mark.parametrize("outcome", ["exception", "oversized", "non-object"])
def test_unknown_handler_outcome_blocks_only_its_job(directory: Path, outcome: str) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    store.submit(V4, {"not_public": True})
    store.submit(V7, {})

    def handler(*_: Any) -> Any:
        if outcome == "exception":
            raise RuntimeError("internal exception message")
        if outcome == "oversized":
            return {"too_large": "a" * 16384}
        return ["not an object"]

    blocked = {"request_id": V4, "state": "blocked"}
    assert store.run_once(handler) == store.job(V4) == blocked
    assert store.submit(V4, {"not_public": True}) == blocked
    assert store.run_once(lambda *_: {}) == {"request_id": V7, "state": "succeeded", "result": {}}


@contextmanager
def _paused_worker(directory: Path) -> Iterator[subprocess.Popen[str]]:
    script = """
import json, sys
from pathlib import Path
from ear_module_sdk.interactions import ModuleInteractions

def handler(request_id, payload, snapshot):
    print(request_id, flush=True)
    if sys.stdin.readline() != 'finish\\n':
        raise RuntimeError('test interrupted')
    return {"option": snapshot["values"].get("option")}

print(json.dumps(ModuleInteractions(Path(sys.argv[1])).run_once(handler)), flush=True)
"""
    with subprocess.Popen(
        [sys.executable, "-u", "-c", script, str(directory)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            assert select.select([process.stdout], [], [], 8)[0], "worker did not claim a job"
            assert process.stdout.readline().strip() == V4
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=8)


def test_multiple_processes_never_execute_concurrent_handlers_in_one_binding(
    directory: Path,
) -> None:
    api = ModuleInteractions(directory)
    api.initialize({"option": "before"})
    api.submit(V4, {})
    with _paused_worker(directory) as process:
        assert api.submit(V7, {})["state"] == "queued"
        assert api.update_settings(1, {"option": "after"})["revision"] == 2
        assert api.run_once(lambda *_: pytest.fail("worker locks must cross processes")) is None
        assert api.claim_remote() is None
        assert [j["state"] for j in api.jobs()] == ["queued", "processing"]
        remaining, _ = process.communicate("finish\n", timeout=8)
        assert process.returncode == 0
        assert json.loads(remaining) == {
            "request_id": V4,
            "state": "succeeded",
            "result": {"option": "before"},
        }
    assert api.run_once(lambda _, __, snapshot: snapshot["values"]) == {
        "request_id": V7,
        "state": "succeeded",
        "result": {"option": "after"},
    }


def test_killed_processing_job_is_not_replayed(directory: Path) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    store.submit(V4, {})
    with _paused_worker(directory) as process:
        assert store.job(V4)["state"] == "processing"
        process.kill()
        assert process.wait(timeout=8) < 0
    restarted = ModuleInteractions(directory)
    assert restarted.job(V4)["state"] == "processing"
    assert restarted.run_once(lambda *_: pytest.fail("must not replay after death")) is None
    assert restarted.submit(V4, {}) == {"request_id": V4, "state": "blocked"}
    restarted.submit(V7, {})
    assert restarted.run_once(lambda *_: {"ok": True}) == {
        "request_id": V7,
        "state": "succeeded",
        "result": {"ok": True},
    }


def test_remote_claim_snapshot_and_idempotent_finish_survive_restart(directory: Path) -> None:
    store = ModuleInteractions(directory)
    store.initialize({"enabled": False})
    payload = {"private": "synthetic"}
    store.submit(V4, payload)
    store.submit(V7, {})
    settings = store.update_settings(1, {"enabled": True})
    claim = store.claim_remote()
    assert claim is not None
    claim_id = claim["claim_id"]
    assert len(claim_id) == 64 and bytes.fromhex(claim_id).hex() == claim_id
    assert claim == {
        "request_id": V4,
        "payload": payload,
        "settings": settings,
        "claim_id": claim_id,
    }
    assert store.update_settings(2, {"enabled": False})["revision"] == 3
    assert claim["settings"] == settings

    restarted = ModuleInteractions(directory)
    processing = {"request_id": V4, "state": "processing"}
    assert restarted.job(V4) == restarted.submit(V4, payload) == processing
    assert restarted.jobs() == [{"request_id": V7, "state": "queued"}, processing]
    assert restarted.claim_remote() is None
    assert restarted.run_once(lambda *_: pytest.fail("must not displace remote lease")) is None
    assert store.job(V4) == processing
    with closing(sqlite3.connect(directory / DB)) as db:
        assert db.execute("SELECT payload FROM jobs WHERE request_id = ?", (V4,)).fetchone() == (
            None,
        )
        assert db.execute("SELECT claim_hash FROM remote_claims").fetchone()[0] != bytes.fromhex(
            claim_id
        )

    result = {"accepted": True, "size": 1}
    finished = {"request_id": V4, "state": "succeeded", "result": result}
    assert restarted.complete_remote(V4, claim_id, result) == finished
    assert store.job(V4) == store.submit(V4, payload) == finished
    before = (directory / DB).read_bytes()
    assert store.complete_remote(V4, claim_id, {"size": 1, "accepted": True}) == finished
    with pytest.raises(InteractionConflict, match=r"^claim_denied$"):
        store.complete_remote(V4, claim_id, {"accepted": False})
    with pytest.raises(InteractionConflict, match=r"^claim_denied$"):
        store.complete_remote(V4, claim_id, None)
    assert (directory / DB).read_bytes() == before
    assert store.job(V4) == finished

    second = restarted.claim_remote()
    assert second is not None and second["request_id"] == V7 and second["claim_id"] != claim_id
    blocked = {"request_id": V7, "state": "blocked"}
    assert store.complete_remote(V7, second["claim_id"], None) == blocked
    assert restarted.complete_remote(V7, second["claim_id"], None) == blocked
    assert store.claim_remote() is None
    assert store.submit(V7, {}) == blocked


def test_remote_claim_and_conflicting_completions_are_serialized(directory: Path) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    store.submit(V4, {})
    store.submit(V7, {})
    ready = Barrier(2, timeout=5)

    def claim(_: int) -> dict[str, Any] | None:
        session = ModuleInteractions(directory)
        ready.wait()
        return session.claim_remote()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, range(2)))
    assert claims.count(None) == 1
    claimed = next(c for c in claims if c is not None)
    assert claimed["request_id"] == V4
    assert store.job(V7)["state"] == "queued"

    def complete(worker: int) -> str:
        session = ModuleInteractions(directory)
        ready.wait()
        try:
            job = session.complete_remote(V4, claimed["claim_id"], {"worker": worker})
        except InteractionConflict as exc:
            return exc.code
        assert job["result"] == {"worker": worker}
        return job["state"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(complete, range(2))) == ["claim_denied", "succeeded"]
    assert store.job(V4)["result"] in ({"worker": 0}, {"worker": 1})


def test_remote_claim_rejects_other_binding_requests_and_bad_inputs(directory: Path) -> None:
    other = directory.with_name("other")
    other.mkdir(mode=0o700)
    one, two = ModuleInteractions(directory), ModuleInteractions(other)
    for store in (one, two):
        store.initialize({})
        store.submit(V4, {})
        store.submit(V7, {})
    first, second = one.claim_remote(), two.claim_remote()
    assert first is not None and second is not None
    with pytest.raises(ValueError, match=r"^invalid claim_id$"):
        one.complete_remote(V4, " " * 64, {})
    with pytest.raises(ValueError, match="canonical UUID"):
        one.complete_remote(V4.upper(), first["claim_id"], {})
    with pytest.raises(ValueError, match="JSON"):
        one.complete_remote(V4, first["claim_id"], {"not_json": float("nan")})
    with pytest.raises(InteractionCapacity, match=r"^json_too_large$"):
        one.complete_remote(V4, first["claim_id"], {"large": "x" * 16384})
    for store, request_id, capability in (
        (two, V4, first["claim_id"]),
        (one, V4, second["claim_id"]),
        (one, V7, first["claim_id"]),
        (one, str(uuid.uuid4()), first["claim_id"]),
    ):
        with pytest.raises(InteractionConflict, match=r"^claim_denied$"):
            store.complete_remote(request_id, capability, {})
    for store, claim in ((one, first), (two, second)):
        assert store.job(V4)["state"] == "processing"
        assert store.job(V7)["state"] == "queued"
        assert store.complete_remote(V4, claim["claim_id"], {})["state"] == "succeeded"


@pytest.mark.parametrize("poller", ["local", "remote"])
def test_expired_remote_claim_denied_without_write_and_never_requeued(
    directory: Path, monkeypatch: pytest.MonkeyPatch, poller: str
) -> None:
    now = 1000 * 10**9
    monkeypatch.setattr("ear_module_sdk.interactions.time_ns", lambda: now)
    store = ModuleInteractions(directory)
    store.initialize({})
    store.submit(V4, {})
    store.submit(V7, {})
    claim = store.claim_remote()
    assert claim is not None
    now += 120 * 10**9 - 1
    assert store.claim_remote() is None
    assert store.run_once(lambda *_: pytest.fail("remote lease is still active")) is None
    now += 1
    before = (directory / DB).read_bytes()
    with pytest.raises(InteractionConflict, match=r"^claim_denied$"):
        store.complete_remote(V4, claim["claim_id"], None)
    assert (directory / DB).read_bytes() == before
    assert store.job(V4)["state"] == "processing"
    assert store.job(V7)["state"] == "queued"

    if poller == "remote":
        next_claim = store.claim_remote()
        assert next_claim is not None and next_claim["request_id"] == V7
        assert store.complete_remote(V7, next_claim["claim_id"], {})["state"] == "succeeded"
        now += 120 * 10**9
        with pytest.raises(InteractionConflict, match=r"^claim_denied$"):
            store.complete_remote(V7, next_claim["claim_id"], {})
    else:

        def handle(request_id: str, *_: Any) -> dict[str, Any]:
            assert request_id == V7
            return {}

        assert store.run_once(handle) == {"request_id": V7, "state": "succeeded", "result": {}}
    with pytest.raises(InteractionConflict, match=r"^claim_denied$"):
        store.complete_remote(V4, claim["claim_id"], None)
    assert store.submit(V4, {}) == {"request_id": V4, "state": "blocked"}
    assert store.job(V7)["state"] == "succeeded"
    assert store.claim_remote() is None


def test_remote_claim_is_atomic_when_handoff_creation_fails(
    directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    store.submit(V4, {"value": 1})

    def failed_entropy(_: int) -> str:
        raise RuntimeError("test interrupted")

    with monkeypatch.context() as patch:
        patch.setattr("ear_module_sdk.interactions.secrets.token_hex", failed_entropy)
        with pytest.raises(RuntimeError, match="test interrupted"):
            store.claim_remote()
    assert store.job(V4)["state"] == "queued"
    claim = store.claim_remote()
    assert claim is not None and claim["payload"] == {"value": 1}


def test_initialize_upgrades_v1_in_place_without_resetting_jobs_or_settings(
    directory: Path,
) -> None:
    store = ModuleInteractions(directory)
    store.initialize({"value": 1})
    updated = store.update_settings(1, {"value": 2})
    store.submit(V4, {"payload": 1})
    done = store.run_once(lambda *_: {"accepted": True})
    store.submit(V7, {"payload": 2})
    with closing(sqlite3.connect(directory / DB, autocommit=True)) as db:
        db.execute("DROP TABLE remote_claims")
        db.execute("DROP INDEX jobs_one_processing")
        db.execute("PRAGMA user_version=1")

    restarted = ModuleInteractions(directory)
    with pytest.raises(InteractionConflict, match=r"^defaults_mismatch$"):
        restarted.initialize({"value": 2})
    with closing(sqlite3.connect(directory / DB)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
    restarted.initialize({"value": 1})
    assert restarted.settings() == updated
    assert restarted.submit(V4, {"payload": 1}) == done
    claim = restarted.claim_remote()
    assert claim is not None and claim["request_id"] == V7 and claim["payload"] == {"payload": 2}


@pytest.mark.parametrize(
    "request_id",
    [
        V4.upper(),
        V4.replace("-", ""),
        "{" + V4 + "}",
        V4.replace("-411a-", "-511a-"),
        V7.replace("-adfc-", "-2dfc-"),
        " " + V7,
        None,
        42,
    ],
)
def test_canonical_uuid_validation(directory: Path, request_id: Any) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    with pytest.raises(ValueError, match="canonical UUIDv4 or UUIDv7"):
        store.submit(request_id, {})
    with pytest.raises(ValueError, match="canonical UUIDv4 or UUIDv7"):
        store.job(request_id)
    assert store.jobs() == []


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 2**53, (1, 2), {15: 2}, "\ud800"])
def test_reject_non_json_values_without_details(directory: Path, value: Any) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    with pytest.raises(ValueError, match="JSON"):
        store.submit(V4, {"data": value})
    with pytest.raises(ValueError, match="JSON"):
        store.update_settings(1, {"data": value})
    assert store.jobs() == []
    assert store.settings() == {"revision": 1, "values": {}}
    with pytest.raises(ValueError, match="expected_revision"):
        store.update_settings(True, {})


def test_encoded_size_depth_and_pending_limits(directory: Path) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    with pytest.raises(InteractionCapacity, match=r"^json_too_large$"):
        store.submit(V4, {"large": "示" * 6000})
    with pytest.raises(InteractionCapacity, match=r"^json_too_large$"):
        store.update_settings(1, {"large": "a" * 65536})
    nested = []
    nested.append(nested)
    with pytest.raises(ValueError, match="nesting"):
        store.submit(V4, {"nested": nested})
    ids = [str(uuid.UUID(int=i, version=4)) for i in range(128)]
    first = ids[0]
    for request_id in ids:
        store.submit(request_id, {})
    assert len(store.jobs()) == 100 and store.jobs()[0]["request_id"] == ids[-1]
    assert store.job(first) == store.submit(first, {}) == {"request_id": first, "state": "queued"}
    with pytest.raises(InteractionCapacity, match=r"^queue_full$"):
        store.submit(V4, {})
    assert store.run_once(lambda *_: {}) == {
        "request_id": first,
        "state": "succeeded",
        "result": {},
    }
    assert store.submit(V4, {})["state"] == "queued"


def test_history_never_evicts_ids_and_revision_cannot_overflow(
    directory: Path, monkeypatch
) -> None:
    monkeypatch.setattr("ear_module_sdk.interactions._MAX_HISTORY", 2)
    store = ModuleInteractions(directory)
    store.initialize({})
    store.submit(V4, {})
    store.run_once(lambda *_: {})
    store.submit(V7, {})
    store.run_once(lambda *_: {})
    with pytest.raises(InteractionCapacity, match=r"^history_full$"):
        store.submit(str(uuid.uuid4()), {})
    with pytest.raises(InteractionConflict, match=r"^request_id_conflict$"):
        store.submit(V4, {"different": True})
    assert store.submit(V4, {})["state"] == "succeeded"
    with closing(sqlite3.connect(directory / DB, autocommit=True)) as connection:
        connection.execute("UPDATE settings SET revision = ?", (2**53 - 1,))
    with pytest.raises(InteractionCapacity, match=r"^revision_exhausted$"):
        store.update_settings(2**53 - 1, {"changed": True})
    assert store.update_settings(2**53 - 1, {}) == {"revision": 2**53 - 1, "values": {}}


@pytest.mark.parametrize(
    "variant",
    [
        "symlink",
        "ancestor_symlink",
        "dotdot",
        "double_root",
        "relative",
        "open_mode",
        "writable_parent",
        "missing",
    ],
)
def test_binding_rejects_unsafe_paths(directory: Path, variant: str) -> None:
    path = directory
    alias = directory.with_name("alias")
    if variant == "symlink":
        alias.symlink_to(directory)
        path = alias
    elif variant == "ancestor_symlink":
        alias.symlink_to(directory.parent)
        path = alias / directory.name
    elif variant == "dotdot":
        path = directory / ".." / directory.name
    elif variant == "double_root":
        path = Path("/" + str(directory))
    elif variant == "relative":
        path = Path(directory.name)
    elif variant == "open_mode":
        directory.chmod(0o750)
    elif variant == "writable_parent":
        directory.parent.chmod(0o770)
    else:
        path = alias
    with pytest.raises(InteractionUnavailable, match=r"^store_unavailable$"):
        ModuleInteractions(path)
    assert not list(directory.iterdir())


@pytest.mark.parametrize("name", [DB, DB + "-journal", DB + "-wal", DB + "-shm", "worker.lock"])
@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "public"])
def test_unsafe_state_files_fail_closed(directory: Path, name: str, kind: str) -> None:
    target = directory.with_name("untouched")
    target.write_text("external data")
    target.chmod(0o600)
    entry = directory / name
    if kind == "symlink":
        entry.symlink_to(target)
    elif kind == "hardlink":
        entry.hardlink_to(target)
    elif kind == "fifo":
        os.mkfifo(entry, 0o600)
    else:
        entry.touch(mode=0o644)
        entry.chmod(0o644)
    store = ModuleInteractions(directory)
    with pytest.raises(InteractionUnavailable, match=r"^store_unavailable$"):
        store.initialize({})
    assert target.read_text() == "external data"
    assert list(directory.iterdir()) == [entry]


def test_replaced_binding_and_unexpected_schema_are_refused(directory: Path) -> None:
    store = ModuleInteractions(directory)
    store.initialize({})
    with closing(sqlite3.connect(directory / DB, autocommit=True)) as connection:
        connection.execute("CREATE TABLE unexpected (data TEXT)")
    with pytest.raises(InteractionUnavailable, match=r"^store_unavailable$"):
        store.settings()
    with pytest.raises(InteractionUnavailable, match=r"^store_unavailable$"):
        store.initialize({})
    moved = directory.with_name("moved")
    directory.rename(moved)
    directory.mkdir(mode=0o700)
    with pytest.raises(InteractionUnavailable, match=r"^store_unavailable$"):
        store.initialize({})
    assert list(directory.iterdir()) == []
