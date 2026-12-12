"""Bounded durable leases, created under exclusive WRITER_GATE; read under shared WRITER_GATE.

No pickle/state blob: one canonical text per record revision, edge, set, grant
specification or processed marker. SQL measures every source before hydration.
Only deployment code may call sweep_expired; transport exposes client methods.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import psycopg
from ear_contracts import (
    DataTypeSpec,
    DependencyRecord,
    ReevaluationResult,
    Registry,
    SemanticRecord,
    SystemRecord,
    VersionRef,
    is_id,
)
from ear_storage_client import InvalidRequest, PermissionDenied, Query
from ear_storage_client.completion import _indexed_result
from ear_storage_client.engine import State, canonical_json
from ear_storage_client.memory import _StateReader
from ear_storage_client.queries import DependencySet
from ear_storage_client.raw_envelope import decode_stored_json
from ear_storage_client.wire import SnapshotProfile
from psycopg import sql

from ear_storage.auth import Principal, can_use_consumer
from ear_storage.causality import record_input_types, visible_trace_sql
from ear_storage.scheduler_access import require_coverage, strict_scheduler
from ear_storage.schema import (
    ProjectionLimit,
    check_schema,
    connection,
    has_type_revisions,
    one,
    table,
    writer,
)


class SnapshotUnavailable(PermissionDenied):
    """Missing, expired, foreign and inactive-owner leases share this generic error."""


@dataclass(frozen=True, slots=True)
class SnapshotLimits:
    max_rows: int = 50_000
    max_bytes: int = 32 * 1024 * 1024
    max_active_leases: int = 4
    default_ttl_seconds: int = 300
    max_ttl_seconds: int = 3600

    def __post_init__(self) -> None:
        values = (
            self.max_rows,
            self.max_bytes,
            self.max_active_leases,
            self.default_ttl_seconds,
            self.max_ttl_seconds,
        )
        if any(type(v) is not int or v < 1 for v in values):
            raise ValueError("snapshot limits must be positive integers")
        if self.default_ttl_seconds > self.max_ttl_seconds:
            raise ValueError("default TTL exceeds maximum TTL")


@dataclass(frozen=True, slots=True)
class SnapshotLease:
    snapshot_id: str
    expires_at: datetime
    commit_seq: int
    item_count: int
    byte_count: int

    def to_json(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "expires_at": self.expires_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "commit_seq": self.commit_seq,
            "item_count": self.item_count,
            "byte_count": self.byte_count,
        }


def validate_lease(conn: psycopg.Connection, principal: Principal, snapshot_id: str) -> None:
    if (
        not is_id(snapshot_id)
        or not conn.execute(
            "SELECT 1 FROM storage.snapshot_leases WHERE snapshot_id=%s AND principal_id=%s "
            "AND expires_at>clock_timestamp()",
            (snapshot_id, principal.id),
        ).fetchone()
    ):
        raise SnapshotUnavailable("snapshot unavailable")
    proof = conn.execute(
        "SELECT record_text FROM storage.snapshot_items WHERE snapshot_id=%s "
        "AND kind='scheduler_coverage' AND item_key='v1'",
        (snapshot_id,),
    ).fetchone()
    # A captured strict lease must never be restored as legacy after trusted
    # registry damage/reconfiguration. Genuine old leases still use their ACLs.
    if proof is not None or strict_scheduler(conn, principal):
        _, revision = require_coverage(conn, principal)
        if proof is None or json.loads(proof[0]) != revision:
            raise SnapshotUnavailable("snapshot coverage changed; create a new snapshot")


_ATTRIBUTION_PROFILES = ("recording_attribution", "location_attribution")


def _profile_module(profile: object) -> str | None:
    if profile in _ATTRIBUTION_PROFILES:
        return str(profile)
    if profile == "transcript_extraction":
        return "extraction"
    return None


_TRANSCRIPT_RAW_TYPES = ("feedback", "transcript_segment")


def _projects_type(profile: SnapshotProfile | None, dtype: str, kind: str) -> bool:
    return (
        profile != "transcript_extraction" or kind != "raw_record" or dtype in _TRANSCRIPT_RAW_TYPES
    )


def _sources(
    conn: psycopg.Connection, principal: Principal, *, profile: SnapshotProfile | None = None
):
    reads = sorted(principal.read_types)
    projected = reads
    if profile == "transcript_extraction":
        # Bound the stored projection before counting rows/bytes. A retained
        # record can still cite an omitted raw type if its cause is ACL-visible.
        projected = [
            dtype
            for (dtype,) in conn.execute(
                "SELECT name FROM storage.registry WHERE name=ANY(%s) "
                "AND (spec_text::jsonb->>'kind'<>'raw_record' OR name=ANY(%s))",
                (reads, list(_TRANSCRIPT_RAW_TYPES)),
            )
        ]
    if strict_scheduler(conn, principal):
        _, revision = require_coverage(conn, principal)
        yield (sql.SQL("SELECT 'scheduler_coverage','v1','',%s::text"), [canonical_json(revision)])
    # All queries yield (kind, key, type, text). Metadata is also counted, not a free blob.
    yield (
        sql.SQL(
            "SELECT 'registry',name,name,json_build_array(spec_text,is_core)::text "
            "FROM storage.registry WHERE name=ANY(%s)"
        ),
        [projected],
    )
    if has_type_revisions(conn):
        yield (
            sql.SQL(
                "SELECT 'type_revision',data_type,data_type,revision::text "
                "FROM storage.type_revisions WHERE data_type=ANY(%s)"
            ),
            [projected],
        )
    if conn.execute("SELECT to_regclass('storage.request_completions')").fetchone() != (None,):
        # A constant marker distinguishes an empty captured index from a legacy lease.
        yield (sql.SQL("SELECT 'completion_index','v1','','1'"), [])
        for (module,) in conn.execute("SELECT module FROM storage.modules"):
            yield (
                sql.SQL(
                    "SELECT 'completion',c.event_id,c.result_type,to_json(c.result_type)::text "
                    "FROM storage.request_completions c JOIN {} r "
                    "ON r.id=c.event_id WHERE c.result_type=ANY(%s) AND {}"
                ).format(table(module, "system_records"), visible_trace_sql(reads)),
                [projected],
            )
    modules = conn.execute(
        "SELECT DISTINCT module FROM storage.identity WHERE data_type=ANY(%s)", (projected,)
    )
    for (module,) in modules:
        for kind, name in (
            ("raw", "raw_records"),
            ("version", "versions"),
            ("system", "system_records"),
        ):
            if (
                kind == "system"
                and profile in _ATTRIBUTION_PROFILES
                and os.getenv("EAR_ATTR_GROUP_VISIBILITY") == "1"
            ):
                # NULL verdicts neither admit a row nor veto its siblings.
                yield (
                    sql.SQL(
                        "WITH checked AS MATERIALIZED ("
                        "SELECT r.id,r.seq,r.data_type,r.record_text,({}) AS allowed FROM {} r"
                        ") "
                        "SELECT %s::text,r.id||'/'||r.seq,r.data_type,r.record_text FROM checked r "
                        "WHERE r.data_type=ANY(%s) AND r.allowed IS TRUE "
                        "AND NOT EXISTS (SELECT 1 FROM checked AS c "
                        "WHERE c.id = r.id AND c.allowed IS FALSE)"
                    ).format(visible_trace_sql(reads), table(module, name)),
                    [kind, projected],
                )
                continue
            yield (
                sql.SQL(
                    "SELECT %s::text,r.id||'/'||r.seq,r.data_type,r.record_text FROM {} r "
                    "WHERE r.data_type=ANY(%s) AND {} AND NOT EXISTS "
                    "(SELECT 1 FROM {} c WHERE c.id=r.id AND NOT ({}))"
                ).format(
                    table(module, name),
                    visible_trace_sql(reads),
                    table(module, name),
                    visible_trace_sql(reads, text="c.record_text", dtype="c.data_type"),
                ),
                [kind, projected],
            )
    if profile is not None:
        # Persist the restriction with the lease; it must survive reconnect/restart.
        yield (sql.SQL("SELECT 'profile','v1','',%s::text"), [canonical_json(profile)])
    else:
        yield (
            sql.SQL(
                "SELECT 'group',s.dependent_id||'/'||s.dependent_version,s.dependent_type,"
                "json_build_array(s.dependent_id,s.dependent_version,s.dependent_type,"
                "s.registered_by,s.registered_at,EXISTS (SELECT 1 FROM "
                "storage.current_dependency_edges e "
                "JOIN storage.identity t ON t.id=e.target_id WHERE e.dependent_id=s.dependent_id "
                "AND e.dependent_version=s.dependent_version AND NOT (t.data_type=ANY(%s))))::text "
                "FROM storage.current_dependency_sets s WHERE s.dependent_type=ANY(%s)"
            ),
            [reads, reads],
        )
        yield (
            sql.SQL(
                "SELECT 'edge',e.dependent_id||'/'||e.dependent_version||'/'||e.target_id,"
                "d.data_type,e.record_text FROM storage.current_dependency_edges e "
                "JOIN storage.identity d ON d.id=e.dependent_id "
                "JOIN storage.identity t ON t.id=e.target_id "
                "WHERE d.data_type=ANY(%s) AND t.data_type=ANY(%s)"
            ),
            [reads, reads],
        )
    # New snapshots must not even count another principal's registered progress.
    registered = conn.execute("SELECT to_regclass('storage.consumers')").fetchone() != (None,)
    owner_filter = (
        " AND NOT EXISTS (SELECT 1 FROM storage.consumers c WHERE c.name=p.consumer "
        "AND (c.principal_id<>%s OR NOT c.enabled))"
        if registered
        else ""
    )
    yield (
        sql.SQL(
            "SELECT 'processed',consumer||'/'||event_id,''::text,"
            "json_build_array(consumer,event_id)::text FROM storage.processed p "
            "WHERE (consumer=%s OR starts_with(consumer,%s))"
        )
        + sql.SQL(owner_filter),
        [principal.module, principal.module + ".", *([principal.id] if registered else [])],
    )


def create_lease(
    conn: psycopg.Connection,
    principal: Principal,
    limits: SnapshotLimits,
    ttl: int | None,
    *,
    profile: SnapshotProfile | None = None,
) -> SnapshotLease:
    if profile is not None:
        module = _profile_module(profile)
        if module is None:
            raise InvalidRequest("invalid snapshot profile")
        if principal.module != module:
            raise PermissionDenied("access denied")
    # PostgreSQL 17: cap the entire materialization transaction, not each SQL alone.
    conn.execute("SET LOCAL transaction_timeout = '30s'")
    ttl = limits.default_ttl_seconds if ttl is None else ttl
    if type(ttl) is not int or not 1 <= ttl <= limits.max_ttl_seconds:
        raise InvalidRequest("invalid snapshot TTL")
    active = one(
        conn,
        "SELECT count(*) FROM storage.snapshot_leases WHERE principal_id=%s "
        "AND expires_at>clock_timestamp()",
        (principal.id,),
    )[0]
    if active >= limits.max_active_leases:
        raise ProjectionLimit("snapshot active lease limit exceeded")
    sources = list(_sources(conn, principal, profile=profile))
    rows = size = 0
    for query, params in sources:
        count, byte_count = one(
            conn,
            sql.SQL(
                "SELECT count(*),coalesce(sum(octet_length(k)+octet_length(i)+"
                "octet_length(t)+octet_length(v)),0) FROM ({}) q(k,i,t,v)"
            ).format(query),
            params,
        )
        rows += count
        size += byte_count
        if rows > limits.max_rows or size > limits.max_bytes:
            raise ProjectionLimit("snapshot row/byte limit exceeded")
    now, expires, seq = one(
        conn,
        "SELECT clock_timestamp(),clock_timestamp()+(%s * interval '1 second'),commit_seq "
        "FROM storage.meta WHERE singleton",
        (ttl,),
    )
    # UUIDv7 timestamp + independently random 74 bits (no predictable monotonic counter).
    value = (int(now.timestamp() * 1000) << 80) | (7 << 76)
    value |= (secrets.randbits(12) << 64) | (2 << 62) | secrets.randbits(62)
    sid = str(UUID(int=value))
    conn.execute(
        "INSERT INTO storage.snapshot_leases VALUES (%s,%s,%s,%s,%s,%s)",
        (sid, principal.id, expires, seq, rows, size),
    )
    actual_size = 0
    insert = "INSERT INTO storage.snapshot_items VALUES (%s,%s,%s,%s,%s)"
    with conn.cursor() as sink:
        for query, params in sources:
            batch: list[tuple[str, str, str, str, str]] = []
            for kind, key, dtype, text in conn.execute(query, params):
                text = canonical_json(json.loads(text))
                actual_size += sum(len(v.encode("utf-8")) for v in (kind, key, dtype, text))
                if actual_size > limits.max_bytes:
                    raise ProjectionLimit("snapshot row/byte limit exceeded")
                batch.append((sid, kind, key, dtype, text))
                if len(batch) == 256:
                    sink.executemany(insert, batch)
                    batch.clear()
            if batch:
                sink.executemany(insert, batch)
    conn.execute(
        "UPDATE storage.snapshot_leases SET byte_count=%s WHERE snapshot_id=%s", (actual_size, sid)
    )
    validate_lease(conn, principal, sid)
    return SnapshotLease(sid, expires, seq, rows, actual_size)


class MaterializedReader(_StateReader):
    """Internal short-lived materialization, never handed to callers without reauthorization."""

    def __init__(
        self,
        state: State,
        registry: Registry,
        principal: Principal,
        systems: dict[str, list[SystemRecord]],
        denied: set[str],
        blocked: set[tuple[str, int]],
        completion_index: bool,
        *,
        profile: SnapshotProfile | None = None,
    ) -> None:
        super().__init__(state, registry)
        self.profile = profile
        self.completion_index = completion_index
        self.principal, self.systems, self.denied, self.blocked = (
            principal,
            systems,
            denied,
            blocked,
        )

    def type_revision(self, data_type: str) -> int:
        self.principal.require_read([data_type])
        if data_type not in self._registry.data_types:
            raise PermissionDenied("access denied")
        if data_type not in self._s.type_revisions:
            # A v8 lease has no revision metadata; never fabricate zero.
            raise SnapshotUnavailable("snapshot lacks collection revisions; create a new snapshot")
        return self._s.type_revisions[data_type]

    def get_reevaluation_result(self, request_event_id: str) -> ReevaluationResult | None:
        if not self.completion_index:
            raise SnapshotUnavailable("snapshot lacks completion index; create a new snapshot")
        dtype = self._s.completions.get(request_event_id)
        if dtype is None:
            return None
        return _indexed_result(
            self._registry, request_event_id, dtype, self._s.system.get(request_event_id)
        )

    def system_history(self, id: str) -> list[SystemRecord]:
        return [r.model_copy(deep=True) for r in self.systems.get(id, [])]

    def dependency_set(self, dependent_id: str, version: int | None = None) -> DependencySet | None:
        if version is None:
            current = self._s.current(dependent_id)
            version = current.version if current is not None else None
        if (dependent_id, version) in self.blocked:
            raise PermissionDenied("access denied")
        return super().dependency_set(dependent_id, version)

    def authorized_read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if self.profile is not None and method in {
            "dependency_set",
            "dependencies_of",
            "dependents_of",
            "stale_dependencies",
        }:
            raise PermissionDenied("snapshot profile does not support dependency reads")
        if method == "type_revision":
            return self.type_revision(args[0])
        if method in {"query", "count"}:
            query = args[0]
            required = {query.data_type}
            if query.unreferenced_by is not None:
                required.add(query.unreferenced_by[0])
            # New grants never retroactively expand the captured scope, even for empty types.
            if not required <= self._registry.data_types.keys():
                raise PermissionDenied("access denied")
        elif method == "is_processed":
            if not self.principal.owns_consumer(args[0]):
                return False
        else:
            ids = args[0] if method in {"get_many", "stale_dependencies"} else [args[0]]
            if self.denied.intersection(ids):
                raise PermissionDenied("access denied")
        return getattr(self, method)(*args, **kwargs)


def attribution_item_filter(
    method: str, args: tuple[object, ...]
) -> tuple[sql.Composable, Sequence[object]] | None:
    if method == "is_processed" and len(args) == 2:
        consumer, event_id = args
        if (
            isinstance(consumer, str)
            and consumer
            and "\x00" not in consumer
            and isinstance(event_id, str)
            and event_id
            and "\x00" not in event_id
        ):
            return sql.SQL("kind='processed' AND item_key=%s"), [consumer + "/" + event_id]
    if method in {"get", "get_many", "get_system_record"} and len(args) == 1:
        batch = args[0]
        ids: Sequence[object] = (batch,)
        if method == "get_many":
            if not isinstance(batch, (list, tuple)) or not 1 <= len(batch) <= 1000:
                return None
            ids = cast(Sequence[object], batch)
        if all(isinstance(item, str) and is_id(item) for item in ids):
            return (
                sql.SQL(
                    "kind IN ('raw','version','system','completion') AND "
                    "split_part(item_key,'/',1)=ANY(%s)"
                ),
                [list(ids)],
            )
    if method == "query" and len(args) == 1:
        query = args[0]
        if isinstance(query, Query) and query.unreferenced_by is None:
            return sql.SQL("kind IN ('raw','version','system') AND data_type=%s"), [query.data_type]
    return None


def load_reader(
    conn: psycopg.Connection,
    principal: Principal,
    sid: str,
    limits: SnapshotLimits,
    *,
    operation: tuple[str, tuple[object, ...]] | None = None,
) -> MaterializedReader:
    validate_lease(conn, principal, sid)
    # Recheck actual persisted sizes before driver buffering, including after service restart.
    count, size = one(
        conn,
        "SELECT count(*),coalesce(sum(octet_length(kind)+octet_length(item_key)+"
        "octet_length(data_type)+octet_length(record_text)),0) FROM storage.snapshot_items "
        "WHERE snapshot_id=%s",
        (sid,),
    )
    if count > limits.max_rows or size > limits.max_bytes:
        raise ProjectionLimit("snapshot row/byte limit exceeded")
    state = State()
    completion_index = False
    profile: SnapshotProfile | None = None
    specs: dict[str, DataTypeSpec] = {}
    core: set[str] = set()
    systems: dict[str, list[SystemRecord]] = {}
    versions: dict[str, list[SemanticRecord]] = {}
    denied: set[str] = set()
    blocked: set[tuple[str, int]] = set()
    groups: list[Sequence[Any]] = []
    edges: dict[tuple[str, int], list[DependencyRecord]] = {}
    # The caller holds the shared gate throughout this hydration. Check current
    # ownership once per consumer, including denials, never across reads or leases.
    consumer_access: dict[str, bool] = {}
    statement: sql.Composable = sql.SQL(
        "SELECT kind,item_key,data_type,record_text FROM storage.snapshot_items "
        "WHERE snapshot_id=%s"
    )
    params: list[object] = [sid]
    if operation is not None and principal.module in _ATTRIBUTION_PROFILES:
        # The writer can also own unprofiled leases. Only narrow its matching profile;
        # a different marker must reach the full reader's metadata validation.
        scope = attribution_item_filter(*operation)
        if scope and conn.execute(
            "SELECT record_text FROM storage.snapshot_items WHERE snapshot_id=%s "
            "AND kind='profile' AND item_key='v1'",
            (sid,),
        ).fetchone() == (canonical_json(principal.module),):
            clause, values = scope
            statement += sql.SQL(
                " AND (kind IN ('registry','profile','type_revision','completion_index') OR ({}))"
            ).format(clause)
            params.extend(values)
    statement += sql.SQL(" ORDER BY kind,item_key")
    for kind, key, dtype, text in conn.execute(statement, params):
        if kind == "profile":
            try:
                captured = json.loads(text)
            except ValueError:
                raise SnapshotUnavailable("invalid snapshot profile metadata") from None
            if key != "v1" or dtype or _profile_module(captured) != principal.module:
                raise SnapshotUnavailable("invalid snapshot profile metadata")
            profile = captured
            continue
        if kind == "completion_index":
            try:
                marker = json.loads(text)
            except ValueError:
                raise SnapshotUnavailable("invalid completion index metadata") from None
            if key != "v1" or dtype or type(marker) is not int or marker != 1:
                raise SnapshotUnavailable("invalid completion index metadata")
            completion_index = True
            continue
        # The marker sorts before raw/registry items. Old leases may have
        # persisted the broader raw projection; never hydrate those payloads.
        if kind == "raw" and not _projects_type(profile, dtype, "raw_record"):
            continue
        if dtype and dtype not in principal.read_types:
            if kind in {"raw", "version", "system", "completion"}:
                denied.add(key.split("/")[0])
            continue
        if kind == "completion":
            if json.loads(text) != dtype:
                raise SnapshotUnavailable("invalid completion index metadata")
            state.completions[key] = dtype
        elif kind == "registry":
            spec_text, is_core = json.loads(text)
            spec = DataTypeSpec.from_json(dtype, json.loads(spec_text))
            if not _projects_type(profile, dtype, spec.kind):
                continue
            specs[dtype] = spec
            if is_core:
                core.add(dtype)
        elif kind == "type_revision":
            if profile == "transcript_extraction" and dtype not in specs:
                continue
            revision = json.loads(text)
            if type(revision) is not int or revision < 0:
                raise SnapshotUnavailable("invalid collection revision metadata")
            state.type_revisions[dtype] = revision
        elif kind == "raw":
            raw = decode_stored_json(text)
            # Snapshot keys sort lexically (e.g. /10 before /2), not by numeric version.
            latest = state.raw.get(raw.id)
            if latest is None or raw.version > latest.version:
                if latest is not None:
                    state.prior[(raw.id, latest.version)] = latest
                state.raw[raw.id] = raw
            else:
                state.prior[(raw.id, raw.version)] = raw
        elif kind == "version":
            record = SemanticRecord.model_validate_json(text)
            if any(t.cause.data_type not in principal.read_types for t in record.additional_causes):
                denied.add(record.id)
                continue
            versions.setdefault(record.id, []).append(record)
        elif kind == "system":
            system = SystemRecord.model_validate_json(text)
            if (
                not record_input_types(system, Registry(specs, {}, frozenset(core)))
                <= principal.read_types
            ):
                denied.add(system.id)
                continue
            systems.setdefault(system.id, []).append(system)
        elif kind == "group":
            groups.append(json.loads(text))
        elif kind == "edge":
            edge = DependencyRecord.model_validate_json(text)
            group_key = (edge.dependent.id, edge.dependent.version)
            if edge.depends_on.data_type not in principal.read_types:
                blocked.add(group_key)
                continue
            edges.setdefault(group_key, []).append(edge)
            state.deps_by_target[edge.depends_on.id] = state.deps_by_target.get(
                edge.depends_on.id, frozenset()
            ) | {group_key}
        elif kind == "processed":
            consumer, event = json.loads(text)
            if consumer not in consumer_access:
                consumer_access[consumer] = can_use_consumer(conn, principal, consumer)
            if consumer_access[consumer]:
                state.processed[(consumer, event)] = None
    state.versions = {
        id: tuple(sorted(vs, key=lambda r: r.version))
        for id, vs in versions.items()
        if id not in denied
    }
    for id, history in systems.items():
        history.sort(key=lambda r: r.revision)
        state.system[id] = history[-1]
    state.completions = {
        eid: dtype for eid, dtype in state.completions.items() if eid in state.system
    }
    for id, version, dtype, who, when, hidden in groups:
        group_key = (id, version)
        if hidden:
            blocked.add(group_key)
        state.deps[group_key] = DependencySet(
            VersionRef(data_type=dtype, id=id, version=version),
            tuple(sorted(edges.get(group_key, []), key=lambda e: e.depends_on.id)),
            who,
            datetime.fromisoformat(when),
        )
    return MaterializedReader(
        state,
        Registry(specs, {}, frozenset(core)),
        principal,
        systems,
        denied,
        blocked,
        completion_index,
        profile=profile,
    )


def sweep_expired(dsn: str, *, batch_size: int = 100) -> int:
    """Deployment-only maintenance: one bounded batch, never loop until empty."""
    if type(batch_size) is not int or not 1 <= batch_size <= 1000:
        raise InvalidRequest("invalid snapshot cleanup batch size")
    with connection(dsn) as conn, writer(conn):
        check_schema(conn)
        conn.execute("SET LOCAL transaction_timeout = '30s'")
        rows = conn.execute(
            "DELETE FROM storage.snapshot_leases WHERE snapshot_id IN "
            "(SELECT snapshot_id FROM storage.snapshot_leases WHERE expires_at<=clock_timestamp() "
            "ORDER BY expires_at,snapshot_id LIMIT %s) RETURNING snapshot_id",
            (batch_size,),
        ).fetchall()
        return len(rows)
