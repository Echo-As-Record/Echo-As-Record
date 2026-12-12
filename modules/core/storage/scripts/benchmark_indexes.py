"""Synthetic index acceptance using only the existing isolated PostgreSQL fixture.

EAR_RUN_POSTGRES_TESTS=1 uv run python modules/core/storage/scripts/benchmark_indexes.py
Measures the real Reader-generated trigger query, including identity join and paging.
"""

import asyncio
import json
import runpy
import statistics
from contextlib import closing
from pathlib import Path
from typing import cast

import psycopg
from ear_contracts import SystemRecord
from ear_storage import bootstrap, migrate
from ear_storage.indexes import index_name, reconcile, set_indexed_fields
from ear_storage.reader import PostgresReader
from ear_storage_client import Query
from ear_storage_client.engine import canonical_json

SCHEMA = "dependency_core_v1"  # Historic propagation payload used for index benchmarks.


class Explain:
    """Intercept the Reader's final query without duplicating its SQL builder."""

    def __init__(self, conn):
        self.conn = conn
        self.plan = None

    def execute(self, statement, params=None):
        from psycopg import sql

        if not isinstance(statement, sql.Composed):
            return self.conn.execute(statement, params)
        # EXPLAIN SELECT with bound values can plan as constants even when the session
        # forces generic plans. Explain the actual prepared Reader SELECT instead.
        assert params is not None
        result = self.conn.execute(statement, params, prepare=True)
        prepared = self.conn.execute(
            "SELECT name,generic_plans FROM pg_prepared_statements "
            "WHERE statement LIKE 'SELECT r.record_text FROM %%' "
            "ORDER BY prepare_time DESC LIMIT 1"
        ).fetchone()
        assert prepared is not None and prepared[1] > 0
        explained = self.conn.execute(
            sql.SQL("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE {} ({})").format(
                sql.Identifier(prepared[0]),
                sql.SQL(",").join(sql.Literal(value) for value in params),
            )
        ).fetchone()
        self.plan = explained[0][0]
        return result


def populate(dsn, start, end):
    with psycopg.connect(dsn) as conn:
        with conn.cursor().copy(
            "COPY storage.identity (id,module,data_type,kind,current_seq) FROM STDIN"
        ) as copy:
            for i in range(start, end):
                copy.write_row(
                    (
                        f"01900000-0000-7000-8000-{i:012x}",
                        "dependency",
                        "propagation_record",
                        "system_record",
                        1,
                    )
                )
        with conn.cursor().copy(
            "COPY ear_m_dependency.system_records "
            "(id,seq,data_type,record_text,payload_text,commit_seq) FROM STDIN"
        ) as copy:
            for i in range(start, end):
                payload = {
                    "schema_tag": SCHEMA,
                    "record_kind": "trigger",
                    "status": "open" if i < 50 else "ignored",
                    "reason": "raw_append",
                }
                record = SystemRecord.model_validate(
                    {
                        "id": f"01900000-0000-7000-8000-{i:012x}",
                        "data_type": "propagation_record",
                        "revision": 1,
                        "event_start": None,
                        "event_end": None,
                        "payload": payload,
                        "writer": "dependency",
                        "created_at": "2026-12-10T00:00:00Z",
                        "updated_at": "2026-12-10T00:00:00Z",
                    }
                )
                copy.write_row(
                    (
                        record.id,
                        1,
                        record.data_type,
                        record.model_dump_json(),
                        canonical_json(payload),
                        1,
                    )
                )
        conn.execute("ANALYZE ear_m_dependency.system_records")
        conn.execute("ANALYZE storage.identity")


def measure(dsn, rows, declared):
    set_indexed_fields(dsn, "propagation_record", ("status",) if declared else ())
    assert asyncio.run(reconcile(dsn))["failed"] == 0
    query = Query(
        "propagation_record",
        where={"schema_tag": SCHEMA, "record_kind": "trigger", "status": "open"},
        limit=1000,
    )
    reader = PostgresReader(dsn)
    with psycopg.connect(dsn, prepare_threshold=0) as conn:
        conn.execute("SET plan_cache_mode=force_generic_plan")
        probe = Explain(conn)
        samples = []
        for _ in range(7):
            page = reader._query(cast(psycopg.Connection, probe), query, count=False)
            assert len(page.items) == 50
            assert probe.plan is not None
            samples.append(probe.plan["Execution Time"])
        plan = probe.plan
    assert plan is not None
    if declared:
        assert index_name("dependency", "propagation_record", "status") in json.dumps(plan)
    return {
        "rows": rows,
        "declared": declared,
        "active": 50,
        "median_ms": statistics.median(samples),
        "samples_ms": samples,
        "explain": plan,
    }


def main():
    fixtures = runpy.run_path(str(Path(__file__).parents[1] / "tests/conftest.py"))
    with (
        closing(fixtures["isolated_server"](memory="2g", data_size="1536m")) as server,
        closing(fixtures["isolated_database"](next(server))) as database,
    ):
        dsn = next(database)
        migrate(dsn)
        bootstrap(dsn)
        populate(dsn, 0, 20_000)
        output = [measure(dsn, 20_000, False), measure(dsn, 20_000, True)]
        populate(dsn, 20_000, 200_000)
        output.extend([measure(dsn, 200_000, False), measure(dsn, 200_000, True)])
        print(json.dumps(output, indent=2))


if __name__ == "__main__":
    main()
