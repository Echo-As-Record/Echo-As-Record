"""Exercise the opt-in fast paths against real leases and authenticated PG readers."""

import json
from functools import partial

import psycopg
import pytest
from ear_contracts import new_id
from ear_storage import AuthOperator, PostgresStorage, SnapshotUnavailable, StorageService, migrate
from ear_storage.core_deployment import bootstrap_core
from ear_storage.schema import connection
from ear_storage_client import (
    AppendRaw,
    Context,
    MarkProcessed,
    PermissionDenied,
    PutSystemRecord,
    Query,
)
from ear_storage_client.testing import make_sequential
from psycopg import sql

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("owner", ["attribution", "recording_attribution", "location_attribution"])
def test_attribution_snapshot_fast_paths_match_full_and_preserve_isolation(
    pg_dsn, monkeypatch, owner
):
    split = owner != "attribution"
    location = owner == "location_attribution"
    raw_type, foreign_type = (
        ("gps_point", "voiceprint") if location else ("voiceprint", "gps_point")
    )
    other = (
        ("recording_attribution" if location else "location_attribution") if split else "extraction"
    )
    wrong_profile = "transcript_extraction" if other == "extraction" else other
    system_type = owner + "_state"
    migrate(pg_dsn)
    bootstrap_core(pg_dsn, split=split)
    store = PostgresStorage(pg_dsn)
    issued = AuthOperator(pg_dsn).issue_principal(owner, read_types=[raw_type, system_type])
    peer = AuthOperator(pg_dsn).issue_principal(other, read_types=[foreign_type])
    service = StorageService(pg_dsn)
    client = service.client(issued.token)
    material, foreign = (
        make_sequential(kind, {"fixture": "synthetic"}, start="2026-01-02T00:00:00Z")
        for kind in (raw_type, foreign_type)
    )
    sid, event = new_id(), new_id()
    store.client("adapter").write(
        [AppendRaw(material), AppendRaw(foreign)], Context.system()
    ).check()
    store.client(owner).write(
        [
            PutSystemRecord(system_type, sid, {"n": 1}),
            PutSystemRecord(system_type, sid, {"n": 2}, 1),
            MarkProcessed(owner, event),
        ],
        Context.system(),
    ).check()

    # Observe statements sent to PostgreSQL, not just the environment or helper return.
    # Always execute the original statement; no mock rows, planner or timings.
    statements = []
    original = psycopg.Connection.execute

    def traced(conn, statement, *args, **kwargs):
        result = original(conn, statement, *args, **kwargs)
        statements.append(
            statement.as_string(conn) if isinstance(statement, sql.Composable) else statement
        )
        return result

    monkeypatch.setattr(psycopg.Connection, "execute", traced)
    expected_projection = expected_values = None
    for grouped, scoped in ((False, False), (True, False), (False, True), (True, True)):
        monkeypatch.setenv("EAR_ATTR_GROUP_VISIBILITY", str(int(grouped)))
        monkeypatch.setenv("EAR_ATTR_SCOPED_READS", str(int(scoped)))
        statements.clear()
        lease = client.create_snapshot(profile=owner)
        view = client.read_snapshot(lease.snapshot_id)
        try:
            assert any("AS MATERIALIZED" in q for q in statements) == grouped
            with connection(pg_dsn) as conn:
                projection = conn.execute(
                    "SELECT kind,item_key,data_type,record_text FROM storage.snapshot_items "
                    "WHERE snapshot_id=%s ORDER BY kind,item_key",
                    (lease.snapshot_id,),
                ).fetchall()
            if expected_projection is None:
                expected_projection = projection
            assert projection == expected_projection
            values = []
            for operation in (
                partial(view.get, material.id),
                partial(view.get_many, [material.id, sid]),
                partial(view.get_system_record, sid),
                partial(view.is_processed, owner, event),
                partial(view.query, Query(raw_type)),
            ):
                statements.clear()
                values.append(operation())
                reads = [
                    q
                    for q in statements
                    if q.startswith(
                        "SELECT kind,item_key,data_type,record_text FROM storage.snapshot_items"
                    )
                ]
                assert len(reads) == 1
                assert ("AND (kind IN" in reads[0]) == scoped
            if expected_values is None:
                expected_values = values
            assert values == expected_values
            assert values[0].id == material.id and values[2].payload == {"n": 2}
            assert values[3] and [r.id for r in values[4].items] == [material.id]
            assert view.get(foreign.id) is None
            with pytest.raises(PermissionDenied):
                view.query(Query(foreign_type))
            with pytest.raises(SnapshotUnavailable):
                service.read_snapshot(peer.token, lease.snapshot_id).get(material.id)
            with pytest.raises(PermissionDenied):
                client.create_snapshot(profile=wrong_profile)

            # Even a mismatched persisted profile on the caller's OWN lease cannot
            # enable scoped hydration. Test a corrupt marker on a separate read.
            with connection(pg_dsn) as conn:
                conn.execute(
                    "UPDATE storage.snapshot_items SET record_text=%s "
                    "WHERE snapshot_id=%s AND kind='profile'",
                    (json.dumps(wrong_profile), lease.snapshot_id),
                )
            statements.clear()
            with pytest.raises(SnapshotUnavailable, match="profile"):
                view.get(material.id)
            assert not any("AND (kind IN" in q for q in statements)
            with connection(pg_dsn) as conn:
                conn.execute(
                    "UPDATE storage.snapshot_items SET record_text=%s "
                    "WHERE snapshot_id=%s AND kind='profile'",
                    (json.dumps(owner), lease.snapshot_id),
                )
                cur = conn.execute(
                    "UPDATE storage.snapshot_items SET data_type=%s "
                    "WHERE snapshot_id=%s AND kind='completion_index'",
                    (foreign_type, lease.snapshot_id),
                )
                assert cur.rowcount == 1
            with pytest.raises(SnapshotUnavailable, match="completion index"):
                view.get(material.id)
        finally:
            client.release_snapshot(lease.snapshot_id)
