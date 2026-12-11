"""Declared indexes: real concurrent DDL, recovery, and unchanged query results."""

import asyncio
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec, new_id
from ear_storage import PostgresStorage, bootstrap, migrate
from ear_storage.indexes import index_name, maintain, reconcile, set_indexed_fields
from ear_storage.management_input import ManagementInput, PluginTypeInput
from ear_storage.schema import connection
from ear_storage_client import Context, PutSystemRecord, Query
from jsonschema import Draft202012Validator


@pytest.mark.parametrize(
    "fields",
    [["a.b"], ["x'"], [""], ["Status"], ["a"] * 2, ["a", "b", "c", "d", "e"], "status", None, [1]],
)
def test_invalid_declarations(fields):
    with pytest.raises(ValueError):
        DataTypeSpec.from_json(
            "test", {"kind": "system_record", "writer": "test", "indexed_fields": fields}
        )
    with pytest.raises(ValueError):
        PluginTypeInput.model_validate(
            {"name": "test", "kind": "system_record", "indexed_fields": fields}
        )
    schema = json.loads(
        (Path(__file__).parents[4] / "contracts/registry/data-types.schema.json").read_text()
    )
    assert list(
        Draft202012Validator(schema).iter_errors(
            {
                "data_types": {
                    "test": {"kind": "system_record", "writer": "test", "indexed_fields": fields}
                },
                "event_publishers": {},
            }
        )
    )


def test_roundtrip_and_names():
    item = PluginTypeInput(name="test", kind="system_record", indexed_fields=("status",))
    spec = item.spec("test")
    assert DataTypeSpec.from_json(spec.name, spec.to_json()) == spec
    assert DEFAULT_REGISTRY.get("propagation_record").indexed_fields == ("status",)
    old = ManagementInput(
        request_id=new_id(),
        action="register_plugin",
        module="test",
        types=(PluginTypeInput(name="test_record", kind="system_record"),),
    )
    assert "indexed_fields" not in old.payload()["types"][0]
    names = [index_name("a" * 55, "b" * 120, field) for field in ("status", "state")]
    assert names[0] != names[1] and all(len(name.encode()) <= 63 for name in names)
    assert names[0] == index_name("a" * 55, "b" * 120, "status")


def catalog(dsn):
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            "SELECT c.relname,i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid=i.indexrelid "
            "WHERE starts_with(c.relname,'ear_idx_') ORDER BY c.relname"
        ).fetchall()


def setup(dsn):
    migrate(dsn)
    bootstrap(dsn)
    set_indexed_fields(dsn, "propagation_record", ())
    store = PostgresStorage(dsn)
    client = store.client("dependency")
    payloads = [
        {},
        {"status": None},
        {"status": "open"},
        {"status": ["open", None]},
        {"status": {"b": 2, "a": [1]}},
        {"status": False},
        {"status": 1},
    ]
    client.write(
        [PutSystemRecord("propagation_record", new_id(), p) for p in payloads], Context.system()
    ).check()
    return client


def results(client):
    values = [None, "open", ["open", None], {"a": [1], "b": 2}, False, 1, "absent"]
    queries = [
        Query("propagation_record", where={"status": value})
        if mode == "where"
        else Query("propagation_record", contains={"status": value})
        for mode in ("where", "contains")
        for value in values
    ]
    return [(client.query(query), client.count(query)) for query in queries]


@pytest.mark.postgres
def test_build_revoke_idempotence_and_results(pg_dsn):
    client = setup(pg_dsn)
    before = results(client)
    assert [count for _, count in before[:7]] == [1, 1, 1, 1, 1, 1, 0]
    set_indexed_fields(pg_dsn, "propagation_record", ("status",))
    assert catalog(pg_dsn) == []  # Acceptance cannot execute DDL.
    assert results(client) == before
    assert asyncio.run(reconcile(pg_dsn)) == {"created": 1, "dropped": 0, "failed": 0}
    assert results(client) == before
    assert asyncio.run(reconcile(pg_dsn)) == {"created": 0, "dropped": 0, "failed": 0}
    with pytest.raises(ValueError):
        set_indexed_fields(pg_dsn, "propagation_record", ("status", "status"))
    assert client.registry.get("propagation_record").indexed_fields == ("status",)
    set_indexed_fields(pg_dsn, "propagation_record", ())
    assert asyncio.run(reconcile(pg_dsn)) == {"created": 0, "dropped": 1, "failed": 0}
    assert catalog(pg_dsn) == [] and results(client) == before


@pytest.mark.postgres
def test_interrupted_concurrent_build_recovers(pg_dsn):
    client = setup(pg_dsn)
    before = results(client)
    set_indexed_fields(pg_dsn, "propagation_record", ("status",))
    # Keep an old writer open: CREATE INDEX CONCURRENTLY publishes an invalid index,
    # then waits for this transaction. Readers must continue to return identical rows.
    with psycopg.connect(pg_dsn) as blocker, ThreadPoolExecutor(1) as pool:
        blocker.execute("UPDATE ear_m_dependency.system_records SET payload_text=payload_text")
        build = pool.submit(asyncio.run, reconcile(pg_dsn))
        try:
            deadline = time.monotonic() + 10
            with psycopg.connect(pg_dsn, autocommit=True) as observer:
                while time.monotonic() < deadline:
                    row = observer.execute(
                        "SELECT pid FROM pg_stat_progress_create_index "
                        "WHERE phase='waiting for writers before build'"
                    ).fetchone()
                    if row:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("concurrent build did not reach writer wait")
                assert results(client) == before
                assert observer.execute("SELECT pg_cancel_backend(%s)", row).fetchone() == (True,)
                assert build.result(timeout=5)["failed"] == 1
        finally:
            blocker.rollback()
    assert catalog(pg_dsn)[0][1] is False
    assert asyncio.run(reconcile(pg_dsn)) == {"created": 1, "dropped": 1, "failed": 0}
    assert catalog(pg_dsn)[0][1] is True
    assert results(client) == before


@pytest.mark.postgres
def test_kinds_and_unmanaged_indexes(pg_dsn):
    migrate(pg_dsn)
    registry = replace(
        DEFAULT_REGISTRY,
        data_types={
            name: replace(spec, indexed_fields=("status",))
            for name, spec in DEFAULT_REGISTRY.data_types.items()
            if name in {"feedback", "activity", "rule", "propagation_record"}
        },
        core_types=frozenset({"feedback", "activity", "rule", "propagation_record"}),
    )
    bootstrap(pg_dsn, registry)
    with connection(pg_dsn) as conn:
        conn.execute("CREATE INDEX hand_written ON ear_m_dependency.system_records (id)")
    assert asyncio.run(reconcile(pg_dsn))["created"] == 4
    for name in registry.data_types:
        set_indexed_fields(pg_dsn, name, ())
    assert asyncio.run(reconcile(pg_dsn))["dropped"] == 4
    with connection(pg_dsn) as conn:
        assert conn.execute("SELECT to_regclass('ear_m_dependency.hand_written')").fetchone() != (
            None,
        )


@pytest.mark.postgres
def test_background_detects_registration_and_revocation(pg_dsn):
    setup(pg_dsn)

    async def scenario():
        worker = asyncio.create_task(maintain(pg_dsn, interval=0.02))
        try:
            await asyncio.sleep(0.1)  # Let the startup pass observe the empty declaration.
            set_indexed_fields(pg_dsn, "propagation_record", ("status",))
            for _ in range(200):
                if catalog(pg_dsn) and catalog(pg_dsn)[0][1]:
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("background index not ready")
            set_indexed_fields(pg_dsn, "propagation_record", ())
            for _ in range(200):
                if not catalog(pg_dsn):
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("background index not dropped")
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker

    asyncio.run(scenario())


def test_service_lifespan_starts_and_cancels_maintenance(monkeypatch):
    from ear_storage.http import create_app_from_dsn
    from fastapi.testclient import TestClient

    events = []

    async def maintenance(dsn):
        events.append(("start", dsn))
        try:
            await asyncio.Event().wait()
        finally:
            events.append(("stop", dsn))

    monkeypatch.setattr("ear_storage.indexes.maintain", maintenance)
    with TestClient(create_app_from_dsn("synthetic-unused-dsn")) as client:
        assert client.get("/health/live").status_code == 200
        assert events == [("start", "synthetic-unused-dsn")]
    assert events[-1] == ("stop", "synthetic-unused-dsn")


@pytest.mark.postgres
def test_large_indexed_values_do_not_restrict_writes(pg_dsn):
    client = setup(pg_dsn)
    # Synthetic incompressible values exceed the B-tree entry limit. Equality-only
    # HASH indexes retain the exact expression without imposing that write limit.
    large = "".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(256))
    values = [large, [large, None], {"nested": large}]
    for value in values:
        client.write(
            [PutSystemRecord("propagation_record", new_id(), {"status": value})], Context.system()
        ).check()
    set_indexed_fields(pg_dsn, "propagation_record", ("status",))
    assert asyncio.run(reconcile(pg_dsn))["failed"] == 0
    for value in values:
        client.write(
            [PutSystemRecord("propagation_record", new_id(), {"status": value})], Context.system()
        ).check()
        assert client.count(Query("propagation_record", where={"status": value})) == 2
