"""Opt-in GPS intake; no generic writer authority is delegated."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from ear_contracts import (
    Registry,
    SemanticRecord,
    format_utc,
    is_id,
    new_id,
    utcnow,
)
from ear_contracts.location_upload import (
    CHANNEL,
    MAX_BYTES,
    LocationPoint,
    LocationUpload,
)
from ear_contracts.sequential import NewSequentialRecord, SequentialRecord
from ear_storage_client import AppendRaw, Context, PermissionDenied
from ear_storage_client.engine import State, Transaction
from ear_storage_client.wire import load_json
from psycopg import sql

from ear_storage.attribution_profile import split_candidate
from ear_storage.auth import Principal
from ear_storage.backend import PostgresStorage
from ear_storage.causality import record_input_types
from ear_storage.codec import encode_request
from ear_storage.reader import ConnectionBoundReader
from ear_storage.repository import persist, registry_from_db
from ear_storage.scheduler_access import strict_profile
from ear_storage.schema import (
    ProjectionLimit,
    SchemaMismatch,
    bootstrap,
    connection,
    one,
    table,
    writer,
)
from ear_storage.sequential_identity import existing_sequential

GPS = "gps_point"
READ_TYPES = frozenset({GPS, "attribution", "place"})
SPLIT_READ_TYPES = frozenset({GPS, "place_attribution", "place"})
LIST_LIMIT = 25
# This closed endpoint represents exactly one trusted manual-web source per account store.
# Neither channel nor preprocessor is accepted as part of the upload body.
_MANUAL_CHANNEL_ID = "manual-web-gps"
_PREPROCESSOR_ID = "location-upload"
_PREPROCESSOR_VERSION = "1"


@dataclass(frozen=True, slots=True)
class LocationUploadPolicy:
    principal_id: str | None = None

    def __post_init__(self) -> None:
        if self.principal_id is not None and not is_id(self.principal_id):
            raise ValueError("invalid location-upload principal")

    def authorize(self, principal: Principal) -> None:
        if principal.id != self.principal_id or principal.module != CHANNEL or principal.admin:
            raise PermissionDenied("access denied")
        if principal.read_types not in (READ_TYPES, SPLIT_READ_TYPES) or principal.subscribe_types:
            raise PermissionDenied("location intake requires exact scoped grants")


class LocationUploadConflict(Exception):
    """Existing receipt or point does not prove the requested admission."""


def bootstrap_location_upload(dsn: str) -> None:
    """Optional deployment step; run after Storage and existing core identities are ready."""
    bootstrap(dsn, Registry({}), additional_modules=(CHANNEL,))
    with connection(dsn) as conn, writer(conn):
        registry = _registry(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS storage.location_upload_receipts (
                principal_id text NOT NULL REFERENCES storage.principals(id),
                id text NOT NULL,
                received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                point_ids text[] NOT NULL CHECK (cardinality(point_ids) BETWEEN 1 AND 128),
                PRIMARY KEY(principal_id,id)
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS location_upload_receipts_recent
            ON storage.location_upload_receipts (principal_id,received_at DESC,id DESC)
        """)
        relation = _relation(registry)
        conn.execute(
            sql.SQL(
                "CREATE INDEX IF NOT EXISTS location_upload_attribution_subject ON {} "
                "((payload_text::jsonb ->> 'subject_id')) WHERE data_type={} AND NOT superseded"
            ).format(table(registry.writer_of(relation), "versions"), sql.Literal(relation))
        )


def _record(point: LocationPoint) -> NewSequentialRecord:
    return NewSequentialRecord(
        id=point.id,
        data_type=GPS,
        event_start=point.at,
        event_end=point.at,
        collection_channel_id=_MANUAL_CHANNEL_ID,
        preprocessor_id=_PREPROCESSOR_ID,
        preprocessor_version=_PREPROCESSOR_VERSION,
        display_text=f"手动定位：纬度 {point.latitude}°，经度 {point.longitude}°。",
        dedup_key=hashlib.sha256(point.key.encode("ascii")).hexdigest(),
        payload={
            "sampled_at": point.sampled_at,
            "latitude": point.latitude,
            "longitude": point.longitude,
            "accuracy_m": None,
        },
    )


def _verify(raw: object, identifier: str) -> LocationPoint:
    if (
        not isinstance(raw, SequentialRecord)
        or raw.id != identifier
        or raw.data_type != GPS
        or raw.collection_channel_id != _MANUAL_CHANNEL_ID
        or raw.preprocessor_id != _PREPROCESSOR_ID
        or raw.preprocessor_version != _PREPROCESSOR_VERSION
        or raw.payload.keys() != {"sampled_at", "latitude", "longitude", "accuracy_m"}
        or raw.payload["accuracy_m"] is not None
    ):
        raise LocationUploadConflict
    try:
        point = LocationPoint.model_validate(
            {name: raw.payload[name] for name in ("sampled_at", "latitude", "longitude")}
        )
        expected = _record(point)
    except ValueError:
        raise LocationUploadConflict from None
    if (
        expected.id != identifier
        or expected.dedup_key != raw.dedup_key
        or expected.display_text != raw.display_text
        or raw.event_start != point.at
        or raw.event_end != point.at
    ):
        raise LocationUploadConflict
    return point


def _relation(registry: Registry) -> str:
    return "place_attribution" if split_candidate(registry) else "attribution"


def _check_profile_grants(principal: Principal, registry: Registry) -> None:
    if principal.read_types != {GPS, _relation(registry), "place"}:
        raise PermissionDenied("location intake requires matching profile grants")


def _registry(conn: psycopg.Connection) -> Registry:
    registry = registry_from_db(conn)
    if any(spec.writer == CHANNEL for spec in registry.data_types.values()) or any(
        CHANNEL in publishers for publishers in registry.event_publishers.values()
    ):
        raise SchemaMismatch("location intake principal must not own business records or events")
    relation = _relation(registry)
    owner_id = "attribution"
    if relation != "attribution":
        if strict_profile(registry) is None:
            raise SchemaMismatch("invalid split profile")
        owner_id = "location_attribution"
    for name, owner, kind in (
        (GPS, "adapter", "raw_record"),
        (relation, owner_id, "semantic"),
        ("place", owner_id, "semantic"),
    ):
        spec = registry.data_types.get(name)
        if (
            name not in registry.core_types
            or spec is None
            or (spec.writer, spec.kind) != (owner, kind)
            or (name == GPS and not spec.is_sequential_record)
        ):
            raise SchemaMismatch("location intake requires the existing core registry")
    return registry


def admit(
    conn: psycopg.Connection, backend: PostgresStorage, principal: Principal, upload: LocationUpload
) -> tuple[dict, bool]:
    """Caller authenticated and holds the Storage write gate through commit."""
    registry = _registry(conn)
    _check_profile_grants(principal, registry)
    ids = [point.id for point in upload.points]
    expected = {point.id: point for point in upload.points}
    if len(expected) != len(ids):
        raise LocationUploadConflict
    old = conn.execute(
        "SELECT point_ids FROM storage.location_upload_receipts WHERE principal_id=%s AND id=%s",
        (principal.id, upload.id),
    ).fetchone()
    existing = ConnectionBoundReader(conn).get_many(ids)
    for identifier, raw in existing.items():
        if _verify(raw, identifier).key != expected[identifier].key:
            raise LocationUploadConflict
    if old is not None:
        if len(existing) != len(ids) or sorted(old[0]) != sorted(ids):
            raise LocationUploadConflict
        return {"id": upload.id, "state": "accepted", "point_count": len(ids)}, False

    records = [_record(point) for point in upload.points if point.id not in existing]
    ops = tuple(AppendRaw(record) for record in records)
    if ops:
        context = Context.system()
        text = encode_request(ops, context).encode()
        if len(ops) > backend.limits.max_batch_ops or len(text) > backend.limits.max_request_bytes:
            raise ProjectionLimit("location batch too large")
        # The global batch projector reads unrelated current semantic records.
        # Like source-evidence intake, this path is provably raw-only: check
        # occupancy using exact indexed keys under WRITER_GATE, then run the
        # same pure engine and persistence with an empty dependency graph.
        if conn.execute(
            "SELECT 1 FROM storage.identity WHERE id=ANY(%s) LIMIT 1",
            ([op.record.id for op in ops],),
        ).fetchone() or existing_sequential(conn, [record.dedup_identity() for record in records]):
            raise LocationUploadConflict
        before = State()
        txn = Transaction(before.copy(), registry, "adapter", context, utcnow(), new_id())
        txn.run(ops)
        if len(txn.events) != len(ops) or len(txn.s.raw) != len(ops):
            raise LocationUploadConflict
        seq = one(
            conn,
            "UPDATE storage.meta SET commit_seq=commit_seq+1 WHERE singleton RETURNING commit_seq",
        )[0]
        persist(conn, before, txn, seq)
    conn.execute(
        "INSERT INTO storage.location_upload_receipts(principal_id,id,point_ids) VALUES (%s,%s,%s)",
        (principal.id, upload.id, ids),
    )
    return {"id": upload.id, "state": "accepted", "point_count": len(ids)}, True


def _resolve(
    conn: psycopg.Connection, principal: Principal, ids: set[str]
) -> tuple[dict[str, LocationPoint], dict[str, str | None]]:
    registry = _registry(conn)
    _check_profile_grants(principal, registry)
    relation_type = _relation(registry)
    reader = ConnectionBoundReader(conn)
    raw = reader.get_many(sorted(ids))
    if ids != raw.keys():
        raise LocationUploadConflict
    points = {identifier: _verify(raw[identifier], identifier) for identifier in ids}
    rows = conn.execute(
        sql.SQL("""
        SELECT r.record_text FROM {} r
        JOIN storage.identity i ON i.id=r.id AND i.current_seq=r.seq
        WHERE r.data_type=%s AND NOT r.superseded
        AND (r.payload_text::jsonb ->> 'subject_id')=ANY(%s)
        LIMIT %s
        """).format(table(registry.writer_of(relation_type), "versions")),
        (relation_type, sorted(ids), len(ids) + 1),
    ).fetchall()
    if len(rows) > len(ids):
        return points, {}
    relations: dict[str, list[SemanticRecord]] = {}
    for (text,) in rows:
        relation = SemanticRecord.model_validate_json(text)
        subject = relation.payload.get("subject_id")
        if is_id(subject) and subject in ids:
            relations.setdefault(subject, []).append(relation)
    targets_by_subject = {}
    for subject, found in relations.items():
        if len(found) != 1:
            continue
        relation = found[0]
        target = relation.payload.get("target_id")
        if (
            relation.data_type == relation_type
            and not relation.superseded
            and relation.event_start == relation.event_end == points[subject].at
            and relation.payload.get("subject_type") == GPS
            and relation.payload.get("target_type") == "place"
            and is_id(target)
            and record_input_types(relation, registry) <= principal.read_types
        ):
            targets_by_subject[subject] = target
    targets = reader.get_many(sorted(set(targets_by_subject.values())))
    labels: dict[str, str | None] = {}
    for subject, target in targets_by_subject.items():
        place = targets.get(target)
        if (
            not isinstance(place, SemanticRecord)
            or place.data_type != "place"
            or place.superseded
            or not record_input_types(place, registry) <= principal.read_types
        ):
            continue
        name = place.payload.get("name")
        if place.payload.get("is_unknown") is True:
            labels[subject] = None
        elif isinstance(name, str) and name.strip() and len(name) <= 256:
            labels[subject] = name
    return points, labels


def read_uploads(
    conn: psycopg.Connection, principal: Principal, identifier: str | None = None
) -> dict[str, Any] | None:
    if identifier is None:
        rows = conn.execute(
            "SELECT id,received_at,point_ids FROM storage.location_upload_receipts "
            "WHERE principal_id=%s ORDER BY received_at DESC,id DESC LIMIT %s",
            (principal.id, LIST_LIMIT),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id,received_at,point_ids FROM storage.location_upload_receipts "
            "WHERE principal_id=%s AND id=%s",
            (principal.id, identifier),
        ).fetchall()
        if not rows:
            return None
    ids = {pid for _, _, point_ids in rows for pid in point_ids}
    points, labels = _resolve(conn, principal, ids) if ids else ({}, {})

    def summary(row: tuple[str, datetime, list[str]]) -> dict:
        id_, at, pids = row
        try:
            if LocationUpload(points=tuple(points[pid] for pid in pids)).id != id_:
                raise LocationUploadConflict
        except ValueError:
            raise LocationUploadConflict from None
        return {
            "id": id_,
            "received_at": format_utc(at),
            "point_count": len(pids),
            "state": "processed" if all(pid in labels for pid in pids) else "accepted",
        }

    if identifier is None:
        return {"items": [summary(row) for row in rows]}
    row = rows[0]
    result = summary(row)
    del result["received_at"]
    result["points"] = [
        {**points[pid].projection(), "place_label": labels.get(pid)} for pid in row[2]
    ]
    return result


def decode_upload(raw: bytes) -> LocationUpload:
    if len(raw) > MAX_BYTES:
        raise ProjectionLimit("location input too large")
    return LocationUpload.model_validate(load_json(raw))
