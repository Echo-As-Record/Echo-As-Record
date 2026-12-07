"""Trusted, deployment-opt-in intake of a single immutable evidence revision."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict

import psycopg
from ear_contracts import MODULES, NewRawRecord, RawRecord, Source, is_id, new_id, utcnow
from ear_contracts.optional_sources import SOURCE_EVIDENCE_SPEC, source_evidence_registry
from ear_contracts.source_evidence import SOURCE_EVIDENCE, EvidenceSubmission
from ear_storage_client import AppendRaw, Context, PermissionDenied
from ear_storage_client.engine import State, Transaction, canonical_json
from ear_storage_client.wire import load_json
from psycopg import sql

from ear_storage.auth import Principal
from ear_storage.repository import persist, registry_from_db
from ear_storage.schema import (
    ProjectionLimit,
    SchemaMismatch,
    bootstrap,
    connection,
    module_schema,
    one,
    table,
    writer,
)

BUILTIN_SOURCE_MODULES = ("legacy_ear", "uploaded_recording", "librechat")
# Fixed dedup namespace for this intake contract, not an adapter-supplied software version.
_ADAPTER_VERSION = "source-evidence/1"


def _validate_module(module: str) -> None:
    module_schema(module)
    if module in MODULES or module == "attribution":
        raise ValueError("core application modules cannot be source-evidence input identities")


@dataclass(frozen=True, slots=True)
class SourceEvidencePolicy:
    """Exact (authenticated module, principal UUID) pairs; no implicit grants."""

    allowed_principals: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        pairs = tuple((module, principal_id) for module, principal_id in self.allowed_principals)
        for module, principal_id in pairs:
            _validate_module(module)
            if not is_id(principal_id):
                raise ValueError("invalid source-evidence principal id")
        if len({principal_id for _, principal_id in pairs}) != len(pairs):
            raise ValueError("duplicate source-evidence principal id")
        object.__setattr__(self, "allowed_principals", pairs)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SourceEvidencePolicy:
        value = env.get("EAR_SOURCE_EVIDENCE_PRINCIPALS", "")
        if not value:
            return cls()
        pairs = []
        for entry in value.split(","):
            module, _, principal_id = entry.partition(":")
            pairs.append((module, principal_id))
        return cls(tuple(pairs))


def bootstrap_source_evidence(dsn: str, extra_modules: Iterable[str] = ()) -> None:
    """Explicitly install the optional core type and provision input module namespaces.

    No credentials or permissions are granted here. Application bootstrap remains separate.
    """
    modules = (*BUILTIN_SOURCE_MODULES, *extra_modules)
    for module in modules:
        _validate_module(module)
    bootstrap(dsn, source_evidence_registry(), additional_modules=modules)
    with connection(dsn) as conn, writer(conn):
        # Restrict the expression index to this type: other storage rows do not
        # have the same provenance fields and are not searched by evidence intake.
        conn.execute(
            sql.SQL("""
            CREATE INDEX IF NOT EXISTS ear_source_evidence_identity ON {}
            ((record_text::jsonb #>> '{{source,channel}}'), (payload_text::jsonb ->> 'source_id'))
            WHERE data_type='source_evidence'
        """).format(table("storage", "raw_records"))
        )


class EvidenceReceipt(TypedDict):
    id: str
    outcome: Literal["written", "deduplicated"]


class EvidenceRevisionConflict(Exception):
    """The channel/source ID/revision exists with different content."""


def submit(
    conn: psycopg.Connection,
    principal: Principal,
    policy: SourceEvidencePolicy,
    body: bytes,
    *,
    max_request_bytes: int,
    expected_channel: str | None = None,
) -> EvidenceReceipt:
    """The caller authenticated under WRITER_GATE, held through lookup and append."""
    if (
        principal.admin
        or (principal.module, principal.id) not in policy.allowed_principals
        or (expected_channel is not None and expected_channel != principal.module)
    ):
        raise PermissionDenied("access denied")
    registry = registry_from_db(conn)
    if any(registry.get(name).writer == principal.module for name in registry.core_types):
        raise PermissionDenied("access denied")
    if (
        SOURCE_EVIDENCE not in registry.core_types
        or registry.get(SOURCE_EVIDENCE) != SOURCE_EVIDENCE_SPEC
    ):
        raise PermissionDenied("access denied")
    if len(body) > max_request_bytes:
        raise ProjectionLimit("request byte limit exceeded")
    item = EvidenceSubmission.model_validate(load_json(body))
    channel = principal.module
    payload = item.payload().model_dump(mode="json")
    key = hashlib.sha256(
        canonical_json([channel, item.source_id, item.revision]).encode()
    ).hexdigest()
    old = conn.execute(
        sql.SQL(
            "SELECT r.record_text FROM storage.identity i JOIN {} r ON (r.id,r.seq)=(i.id,1) "
            "WHERE i.kind='raw_record' AND i.data_type=%s AND i.adapter_version=%s "
            "AND i.dedup_key=%s"
        ).format(table("storage", "raw_records")),
        (SOURCE_EVIDENCE, _ADAPTER_VERSION, key),
    ).fetchone()
    if old is not None:
        record = RawRecord.model_validate_json(old[0])
        if (
            record.source.channel != channel
            or record.payload != payload
            or record.event_start != item.event_start
            or record.event_end != item.event_end
        ):
            raise EvidenceRevisionConflict
        return {"id": record.id, "outcome": "deduplicated"}
    # Revisions keep a stable event range; otherwise an interval reader could
    # select an older revision because the newest one moved to another interval.
    anchor = conn.execute(
        sql.SQL("""
        SELECT event_start,event_end FROM {}
        WHERE data_type='source_evidence' AND record_text::jsonb #>> '{{source,channel}}'=%s
        AND payload_text::jsonb ->> 'source_id'=%s LIMIT 1
    """).format(table("storage", "raw_records")),
        (channel, item.source_id),
    ).fetchone()
    if anchor is not None and anchor != (item.event_start, item.event_end):
        raise EvidenceRevisionConflict
    record_id = new_id()
    if conn.execute("SELECT 1 FROM storage.identity WHERE id=%s", (record_id,)).fetchone():
        raise SchemaMismatch("generated evidence id is already occupied")
    raw = NewRawRecord(
        id=record_id,
        data_type=SOURCE_EVIDENCE,
        event_start=item.event_start,
        event_end=item.event_end,
        source=Source(device=channel, channel=channel, user="default"),
        adapter_version=_ADAPTER_VERSION,
        dedup_key=key,
        payload=payload,
    )
    # This is a single known raw append with an unused identity/key. It neither
    # reads nor changes the dependency graph, so there is no graph projection.
    before = State()
    txn = Transaction(before.copy(), registry, "storage", Context.system(), utcnow(), new_id())
    txn.run((AppendRaw(raw),))
    seq = one(
        conn,
        "UPDATE storage.meta SET commit_seq=commit_seq+1 WHERE singleton RETURNING commit_seq",
    )[0]
    persist(conn, before, txn, seq)
    return {"id": record_id, "outcome": "written"}
