"""Storage-owned field indexes, reconciled outside registration/write transactions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import replace

import psycopg
from ear_contracts import DataTypeSpec
from ear_contracts.registry import validate_indexed_fields
from ear_storage_client.engine import canonical_json
from psycopg import sql

from ear_storage.repository import registry_from_db, table_name
from ear_storage.schema import check_schema, connection, module_schema, table, writer

# Session lock is independent of WRITER_GATE: readers/writers never wait for maintenance.
_LOCK = 137037
_PREFIX = "ear_idx_"
_LOG = logging.getLogger(__name__)


def index_name(module: str, data_type: str, field: str) -> str:
    digest = hashlib.sha256(canonical_json([module, data_type, field]).encode()).hexdigest()[:12]
    return f"{_PREFIX}{module}_{data_type}_{field}"[:50] + "_" + digest


def set_indexed_fields(dsn: str, data_type: str, fields: tuple[str, ...]) -> None:
    """Trusted deployment operation; only declaration changes, never executes index DDL."""
    fields = validate_indexed_fields(fields)
    with connection(dsn) as conn, writer(conn):
        check_schema(conn)
        spec = registry_from_db(conn).get(data_type)
        updated = replace(spec, indexed_fields=fields)
        conn.execute(
            "UPDATE storage.registry SET spec_text=%s WHERE name=%s",
            (canonical_json(updated.to_json()), data_type),
        )


async def reconcile(dsn: str) -> dict[str, int]:
    """Idempotent pass over committed declarations; cancelled builds recover next pass.

    ear_idx_ is reserved in registered module schemas. No other index is adopted/dropped.
    A declaration may change during DDL: the next pass converges to the latest registry.
    """
    counts = {"created": 0, "dropped": 0, "failed": 0}
    async with await psycopg.AsyncConnection.connect(
        dsn, autocommit=True, connect_timeout=5
    ) as conn:
        cursor = await conn.execute("SELECT pg_try_advisory_lock(%s)", (_LOCK,))
        if await cursor.fetchone() != (True,):
            return counts
        # Session close releases the maintenance lock, including cancellation/failure.
        await conn.execute("SET lock_timeout='5s'")
        cursor = await conn.execute("SELECT name,spec_text FROM storage.registry ORDER BY name")
        specs = [
            DataTypeSpec.from_json(name, json.loads(body)) for name, body in await cursor.fetchall()
        ]
        desired = {
            (module_schema(spec.writer), index_name(spec.writer, spec.name, field)): (spec, field)
            for spec in specs
            for field in spec.indexed_fields
        }
        cursor = await conn.execute(
            "SELECT n.nspname,c.relname,i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid=i.indexrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN storage.modules m ON m.schema_name=n.nspname "
            "WHERE starts_with(c.relname, %s)",
            (_PREFIX,),
        )
        existing = {(schema, name): valid for schema, name, valid in await cursor.fetchall()}
        for key, valid in existing.items():
            if key in desired and valid:
                continue
            try:
                await conn.execute(
                    sql.SQL("DROP INDEX CONCURRENTLY IF EXISTS {}").format(sql.Identifier(*key))
                )
                counts["dropped"] += 1
            except psycopg.Error:
                counts["failed"] += 1
                _LOG.warning("field_index_drop_failed")
        for key, (spec, field) in desired.items():
            if existing.get(key):
                continue
            try:
                await conn.execute(
                    sql.SQL(
                        "CREATE INDEX CONCURRENTLY {} ON {} USING hash "
                        "(((payload_text::json -> {})::text)) WHERE data_type = {}"
                    ).format(
                        sql.Identifier(key[1]),
                        table(spec.writer, table_name(spec.kind)),
                        sql.Literal(field),
                        sql.Literal(spec.name),
                    )
                )
                counts["created"] += 1
            except psycopg.Error:
                counts["failed"] += 1
                # Do not log SQL, payloads, or connection diagnostics.
                _LOG.warning("field_index_create_failed")
    return counts


async def maintain(dsn: str, *, interval: float = 5.0) -> None:
    """Startup pass, then detect committed registration changes and retry failures."""
    while True:
        try:
            await reconcile(dsn)
        except (psycopg.Error, ValueError, LookupError):
            _LOG.warning("field_index_maintenance_failed")
        await asyncio.sleep(interval)
