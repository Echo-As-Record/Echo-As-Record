"""Token-authenticated service with bounded persistent leases; HTTP is in http.py.

Read-only operations take shared WRITER_GATE; mutations take it exclusively. Revocation
commits only after earlier admitted operations finish; any operation admitted
after it sees fresh credentials/grants. No lock survives a method return.
Owner writes need active identity and ownership, not an implicit owner read grant.
Write receipts (including replay) are metadata, not a read of the owner's payload.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import psycopg
from ear_contracts import (
    DependencyRecord,
    LLMCallRecord,
    Record,
    ReevaluationRequested,
    ReevaluationResult,
    Registry,
    SemanticRecord,
    SystemRecord,
    is_id,
    new_id,
)
from ear_contracts.sequential import SequentialRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE
from ear_storage_client import (
    AppendRaw,
    AssertTypeRevision,
    Context,
    EditTranscriptText,
    FinishReevaluation,
    InvalidRequest,
    MarkProcessed,
    ModelBodyPolicy,
    PermissionDenied,
    PublishReevaluation,
    PutSystemRecord,
    Query,
    RegisterDependencies,
    WriteOp,
    WriteResult,
)
from ear_storage_client.preflight import LLMCallPreflight, validate_preflight
from ear_storage_client.queries import DependencySet, Page, StaleDependency
from ear_storage_client.results import Conflict
from ear_storage_client.wire import (
    SnapshotProfile,
    decode_result,
    encode_result,
    recording_receipt_proof,
)

from ear_storage import attribution_profile, location_upload
from ear_storage.auth import (
    AuthenticationError,
    Principal,
    authenticate,
    can_use_consumer,
    token_digest,
)
from ear_storage.backend import PostgresClient, PostgresStorage
from ear_storage.causality import record_input_types
from ear_storage.codec import EVENT_ADAPTER, decode_request, encode_request
from ear_storage.consumers import ConsumerPolicy, ConsumerService, approved_filters, authorize_event
from ear_storage.reader import ConnectionBoundReader
from ear_storage.recording_publish import RecordingPublishPolicy, require_new_batch
from ear_storage.relay import RelayConfig
from ear_storage.repository import Limits, registry_from_db
from ear_storage.scheduler_access import (
    GRAPH_READS,
    authorize_propagation_write,
    authorize_publication,
    guard_graph,
    scheduler_state,
)
from ear_storage.schema import ProjectionLimit, check_schema, connection, writer
from ear_storage.schema import reader as read_gate
from ear_storage.snapshots import (
    SnapshotLease,
    SnapshotLimits,
    SnapshotUnavailable,
    create_lease,
    load_reader,
    validate_lease,
)
from ear_storage.source_evidence import EvidenceReceipt, SourceEvidencePolicy, submit


def _adopted_marker_replay(
    conn: psycopg.Connection, principal: Principal, op: MarkProcessed, request_id: str, digest: str
) -> bool:
    """Only replay an exact existing receipt after deployment-attested legacy ownership.

    This never grants permission to execute a new marker or bypass receipt read checks.
    The caller holds WRITER_GATE and has checked any registered consumer's enabled owner.
    """
    return (
        conn.execute(
            "SELECT 1 FROM storage.consumer_identities c "
            "JOIN storage.processed p ON p.consumer=c.name "
            "JOIN storage.idempotency i ON i.scope=%s AND i.request_id=%s "
            "WHERE c.name=%s AND c.principal_id=%s AND p.event_id=%s AND i.fingerprint=%s",
            (
                "principal:" + principal.id,
                request_id,
                op.consumer,
                principal.id,
                op.event_id,
                digest,
            ),
        ).fetchone()
        is not None
    )


def _write_permissions(
    principal: Principal,
    reader: ConnectionBoundReader,
    registry: Registry,
    ops: Sequence[WriteOp],
    context: Context,
) -> frozenset[str]:
    reads: set[str] = {t.cause.data_type for t in context.additional_causes}
    reads.update(
        attribution_profile.referenced_scope(
            principal.module, reader, registry, ops, principal.read_types
        )
    )
    referenced_ids: list[str] = [t.cause.data_id for t in context.additional_causes]
    # Authorize raw outbox source types before model/index validation or replay.
    principal.require_read(reads)
    if context.request_event_id is not None:
        row = reader._conn.execute(
            "SELECT event_text FROM storage.outbox WHERE event_id=%s",
            (context.request_event_id,),
        ).fetchone()
        if row is not None:
            metadata = json.loads(row[0])
            if metadata.get("event_type") == "reevaluation_requested":
                reads.add(metadata.get("target_type", ""))
                referenced_ids.append(metadata.get("target_id", ""))
                causes = [metadata.get("cause", {})]
                causes.extend(t.get("cause", {}) for t in metadata.get("additional_causes", []))
                for cause in causes:
                    reads.add(cause.get("data_type", ""))
                    referenced_ids.append(cause.get("data_id", ""))
                principal.require_read(reads)
    for op in ops:
        if isinstance(op, FinishReevaluation):
            result = op.result
            spec = registry.data_types.get(result.target_type)
            if spec is None or spec.writer != principal.module:
                raise PermissionDenied("access denied")
            reads.add(result.target_type)
            reads.update(c.data_type for c in result.extra_causes)
            reads.update(t.cause.data_type for t in result.additional_causes)
            referenced_ids.extend(t.cause.data_id for t in result.additional_causes)
            referenced_ids.append(result.target_id)
            referenced_ids.extend(c.data_id for c in result.extra_causes)
            event = None
            # Outbox is authoritative; do not validate or reveal persisted request
            # metadata before current authorization has covered its input types.
            row = reader._conn.execute(
                "SELECT event_text FROM storage.outbox WHERE event_id=%s",
                (result.request_event_id,),
            ).fetchone()
            if row is not None:
                event = EVENT_ADAPTER.validate_json(row[0])
                if isinstance(event, ReevaluationRequested):
                    reads.update((event.target_type, event.cause.data_type))
                    reads.update(t.cause.data_type for t in event.additional_causes)
                    referenced_ids.extend(t.cause.data_id for t in event.additional_causes)
                    referenced_ids.extend((event.target_id, event.cause.data_id))
            principal.require_read(reads)
            if row is not None and isinstance(event, ReevaluationRequested):
                owner = registry.data_types.get(event.target_type)
                if owner is None or owner.writer != principal.module:
                    raise PermissionDenied("access denied")
            continue
        if isinstance(op, EditTranscriptText):
            if principal.module != "api":
                raise PermissionDenied("access denied")
            principal.require_read(["transcript_segment"])
            reads.add("transcript_segment")
            continue
        if isinstance(op, AssertTypeRevision):
            principal.require_read([op.data_type])
            if op.data_type not in registry.data_types:
                raise PermissionDenied("access denied")
            reads.add(op.data_type)
            continue
        if isinstance(op, MarkProcessed):
            if not principal.owns_consumer(op.consumer):
                raise PermissionDenied("access denied")
            continue
        if isinstance(op, PublishReevaluation):
            if principal.module not in registry.publishers_of("reevaluation_requested"):
                raise PermissionDenied("access denied")
            reads.update((op.target_type, op.cause.data_type))
            reads.update(t.cause.data_type for t in op.additional_causes)
            referenced_ids.extend(t.cause.data_id for t in op.additional_causes)
            referenced_ids.extend((op.target_id, op.cause.data_id))
            continue
        dtype = (
            op.record.data_type
            if isinstance(op, AppendRaw)
            else op.dependent_type
            if isinstance(op, RegisterDependencies)
            else op.data_type
        )
        spec = registry.data_types.get(dtype)
        if dtype == SOURCE_EVIDENCE or spec is None or spec.writer != principal.module:
            raise PermissionDenied("access denied")
        if isinstance(op, PutSystemRecord) and spec.llm_call_metadata:
            try:
                call = LLMCallRecord.model_validate(dict(op.payload))
            except ValueError:
                raise InvalidRequest("invalid call metadata") from None
            reads.update(t.cause.data_type for t in call.additional_causes)
            referenced_ids.extend(t.cause.data_id for t in call.additional_causes)
            if call.request_event_id is not None:
                row = reader._conn.execute(
                    "SELECT event_text FROM storage.outbox WHERE event_id=%s",
                    (call.request_event_id,),
                ).fetchone()
                if row is not None:
                    metadata = json.loads(row[0])
                    if metadata.get("event_type") == "reevaluation_requested":
                        reads.add(metadata["target_type"])
                        referenced_ids.append(metadata["target_id"])
                        for cause in (
                            metadata["cause"],
                            *(t["cause"] for t in metadata.get("additional_causes", [])),
                        ):
                            reads.add(cause["data_type"])
                            referenced_ids.append(cause["data_id"])
            principal.require_read(reads)
        if isinstance(op, RegisterDependencies):
            for item in op.inputs():
                reads.add(item.data_type)
                referenced_ids.append(item.id)
        # Implicit time-source reads must not become an existence/timestamp oracle.
        if spec.time_from is not None:
            payload = getattr(op, "payload", {})
            source = payload.get(spec.time_from)
            if isinstance(source, str):
                referenced_ids.append(source)
    reads.update(reader.record_types(referenced_ids).values())
    principal.require_read(reads)
    return frozenset(reads)


def _attribution_mode(registry: Registry) -> str:
    return "split" if attribution_profile.supported(registry) else "unavailable"


class StorageService:
    """Trusted composition root. Only client(token) belongs at an untrusted boundary.

    AuthOperator is intentionally separate, never accessible through AuthenticatedClient.
    Python object introspection is not a sandbox; plugins will use the future transport.
    """

    def __init__(
        self,
        dsn: str,
        *,
        limits: Limits | None = None,
        snapshot_limits: SnapshotLimits | None = None,
        relay_config: RelayConfig | None = None,
        consumer_policy: ConsumerPolicy | None = None,
        model_body_policy: ModelBodyPolicy | None = None,
        source_evidence_policy: SourceEvidencePolicy | None = None,
        location_upload_policy: location_upload.LocationUploadPolicy | None = None,
        recording_publish_policy: RecordingPublishPolicy | None = None,
    ) -> None:
        self._recording_publish_policy = recording_publish_policy or RecordingPublishPolicy()
        self.consumers = (
            ConsumerService(
                dsn,
                relay_config,
                consumer_policy,
                recording_publish_policy=self._recording_publish_policy,
            )
            if relay_config
            else None
        )
        self._backend = PostgresStorage(dsn, limits=limits, model_body_policy=model_body_policy)
        self._snapshot_limits = snapshot_limits or SnapshotLimits()
        self._source_evidence_policy = source_evidence_policy or SourceEvidencePolicy()
        self._location_upload_policy = (
            location_upload_policy or location_upload.LocationUploadPolicy()
        )

    def client(self, token: str) -> AuthenticatedClient:
        return AuthenticatedClient(
            self._backend,
            token_digest(token),
            self._snapshot_limits,
            source_evidence_policy=self._source_evidence_policy,
            location_upload_policy=self._location_upload_policy,
            recording_publish_policy=self._recording_publish_policy,
        )

    def create_snapshot(self, token: str, *, ttl_seconds: int | None = None) -> SnapshotLease:
        return self.client(token).create_snapshot(ttl_seconds=ttl_seconds)

    def read_snapshot(self, token: str, snapshot_id: str) -> SnapshotReader:
        return self.client(token).read_snapshot(snapshot_id)

    def release_snapshot(self, token: str, snapshot_id: str) -> None:
        self.client(token).release_snapshot(snapshot_id)


class AuthorizedReaderMethods:
    def _read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def type_revision(self, data_type: str) -> int:
        return self._read("type_revision", data_type)

    def get(self, id: str) -> Record | None:
        return self._read("get", id)

    def get_version(self, id: str, version: int) -> Record | None:
        return self._read("get_version", id, version)

    def history(self, id: str) -> list[SemanticRecord]:
        return self._read("history", id)

    def get_many(self, ids: Sequence[str]) -> dict[str, Record]:
        return self._read("get_many", ids)

    def get_reevaluation_result(self, request_event_id: str) -> ReevaluationResult | None:
        return self._read("get_reevaluation_result", request_event_id)

    def get_system_record(self, id: str) -> SystemRecord | None:
        return self._read("get_system_record", id)

    def system_history(self, id: str) -> list[SystemRecord]:
        return self._read("system_history", id)

    def query(self, query: Query) -> Page:
        return self._read("query", query)

    def count(self, query: Query) -> int:
        return self._read("count", query)

    def dependency_set(self, dependent_id: str, version: int | None = None) -> DependencySet | None:
        return self._read("dependency_set", dependent_id, version)

    def dependencies_of(
        self, dependent_id: str, version: int | None = None
    ) -> list[DependencyRecord]:
        found = self.dependency_set(dependent_id, version)
        return [] if found is None else list(found.dependencies)

    def dependents_of(
        self, target_id: str, *, only_current_dependents: bool = True
    ) -> list[DependencyRecord]:
        return self._read(
            "dependents_of", target_id, only_current_dependents=only_current_dependents
        )

    def stale_dependencies(
        self, targets: Sequence[str], *, only_current_dependents: bool = True
    ) -> list[StaleDependency]:
        return self._read(
            "stale_dependencies", targets, only_current_dependents=only_current_dependents
        )

    def is_processed(self, consumer: str, event_id: str) -> bool:
        return self._read("is_processed", consumer, event_id)


class AuthenticatedClient(AuthorizedReaderMethods):
    def __init__(
        self,
        backend: PostgresStorage,
        digest: str,
        snapshot_limits: SnapshotLimits | None = None,
        *,
        source_evidence_policy: SourceEvidencePolicy | None = None,
        location_upload_policy: location_upload.LocationUploadPolicy | None = None,
        recording_publish_policy: RecordingPublishPolicy | None = None,
    ) -> None:
        self._backend, self._digest = backend, digest
        self._recording_publish_policy = recording_publish_policy or RecordingPublishPolicy()
        self._source_evidence_policy = source_evidence_policy or SourceEvidencePolicy()
        self._location_upload_policy = (
            location_upload_policy or location_upload.LocationUploadPolicy()
        )
        self._snapshot_limits = snapshot_limits or SnapshotLimits()

    @contextmanager
    def _session(
        self, *, shared: bool = False, allow_recording_publish: bool = False
    ) -> Iterator[tuple[psycopg.Connection, Principal, ConnectionBoundReader]]:
        with connection(self._backend._dsn) as conn, read_gate(conn) if shared else writer(conn):
            check_schema(conn)
            principal = authenticate(conn, self._digest)
            if self._recording_publish_policy.scoped(principal):
                # Deny by default (including all special service capabilities).
                if not allow_recording_publish:
                    raise PermissionDenied("access denied")
                self._recording_publish_policy.authorize_identity(principal)
            yield conn, principal, ConnectionBoundReader(conn)

    @property
    def module(self) -> str:
        with self._session(shared=True) as (_conn, principal, _reader):
            return principal.module

    def require_recording_publish_identity(self) -> None:
        with self._session(shared=True, allow_recording_publish=True) as (
            _conn,
            principal,
            _reader,
        ):
            if not self._recording_publish_policy.scoped(principal):
                raise PermissionDenied("access denied")

    def recording_receipt(self, request_id: str, fingerprint: str) -> str | None:
        """Read only this publisher's successful receipt, never event or record bodies."""
        with self._session(shared=True, allow_recording_publish=True) as (conn, principal, _):
            if not self._recording_publish_policy.scoped(principal):
                raise PermissionDenied("access denied")
            if (
                not is_id(request_id)
                or not isinstance(fingerprint, str)
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
            ):
                raise InvalidRequest("invalid recording receipt request")
            row = conn.execute(
                "SELECT result_text FROM storage.idempotency WHERE scope=%s AND request_id=%s "
                "AND fingerprint=%s AND module=%s",
                ("recording_publish:" + principal.id, request_id, fingerprint, principal.module),
            ).fetchone()
            if row is None:
                return None
            result = decode_result(row[0])
            # Reject type coercions (e.g. false -> index 0) in a damaged receipt.
            if (
                not result.ok
                or not is_id(result.batch_id)
                or not result.results
                or encode_result(result) != row[0]
            ):
                return None
            acks = []
            for i, ack in enumerate(result.results):
                if ack.outcome != "written" or ack.index != i or not ack.id or not ack.data_type:
                    return None
                acks.append((i, ack.id, ack.data_type))
            return recording_receipt_proof(request_id, fingerprint, acks)

    @property
    def registry(self) -> Registry:
        return self.registry_metadata()[0]

    def registry_metadata(self) -> tuple[Registry, str]:
        with self._session(shared=True) as (conn, principal, _reader):
            guard_graph(conn, principal)
            registry = registry_from_db(conn)
            types = {
                name: spec
                for name, spec in registry.data_types.items()
                if name in principal.read_types or spec.writer == principal.module
            }
            publishers = {
                event: (principal.module,)
                for event, modules in registry.event_publishers.items()
                if principal.module in modules
            }
            # Expose only the immutable core ownership mode, never hidden type grants.
            # Crucially a feedback-only principal need not be granted person/place reads.
            mode = _attribution_mode(registry)
            return Registry(types, publishers, registry.core_types & frozenset(types)), mode

    def submit_location_upload(self, raw: bytes) -> tuple[dict, bool]:
        with self._session(shared=False) as (conn, principal, _reader):
            self._location_upload_policy.authorize(principal)
            return location_upload.admit(
                conn, self._backend, principal, location_upload.decode_upload(raw)
            )

    def read_location_uploads(self, identifier: str | None = None) -> dict | None:
        if identifier is not None and not is_id(identifier):
            raise InvalidRequest("invalid upload id")
        with self._session(shared=True) as (conn, principal, _reader):
            self._location_upload_policy.authorize(principal)
            return location_upload.read_uploads(conn, principal, identifier)

    def submit_source_evidence(
        self, body: bytes, *, expected_channel: str | None = None
    ) -> EvidenceReceipt:
        with self._session(shared=False) as (conn, principal, _reader):
            return submit(
                conn,
                principal,
                self._source_evidence_policy,
                body,
                max_request_bytes=self._backend.limits.max_request_bytes,
                expected_channel=expected_channel,
            )

    def week_coverage(
        self,
        days: list[tuple[datetime, datetime]],
        include_chat: bool,
        shift: tuple[timedelta, dict[str, list[str]]] | None = None,
    ) -> dict[str, Any]:
        from ear_storage.week_coverage import project

        with self._session(shared=True) as (conn, principal, _reader):
            conn.execute("SET LOCAL statement_timeout = '2000ms'")
            return project(conn, principal, days, include_chat, shift)

    def scheduler_state(self) -> dict[str, Any]:
        with self._session(shared=True) as (conn, principal, _reader):
            return scheduler_state(conn, principal)

    def list_plugin_directory(self, *, limit: int = 50, after: str = "") -> dict[str, Any]:
        """Read-only control plane, independent of business registry/read grants.

        Authenticate and recheck the current API admin under the same admission
        gate as every SELECT. Never submit status feedback or prepare resources.
        """
        from ear_storage.management import _status, require_admin

        with self._session(shared=True) as (conn, principal, _reader):
            require_admin(principal)
            if (
                type(limit) is not int
                or not 1 <= limit <= 100
                or not isinstance(after, str)
                or (after and re.fullmatch(r"[a-z][a-z0-9_]{0,54}", after) is None)
            ):
                raise InvalidRequest("invalid directory pagination")
            rows = conn.execute(
                'SELECT module FROM storage.module_lifecycle WHERE module COLLATE "C" > %s '
                'ORDER BY module COLLATE "C" LIMIT %s',
                (after, limit + 1),
            ).fetchall()
            items = []
            for (module,) in rows[:limit]:
                # Project only registration metadata, never arbitrary spec extensions.
                types = conn.execute(
                    "SELECT name,spec_text::jsonb->>'kind',"
                    "COALESCE((spec_text::jsonb->>'supports_reevaluation')::boolean,false),"
                    "COALESCE((spec_text::jsonb->>'requires_dependencies')::boolean,false) "
                    "FROM storage.registry WHERE NOT is_core "
                    "AND spec_text::jsonb->>'writer'=%s ORDER BY name LIMIT 129",
                    (module,),
                ).fetchall()
                if len(types) > 128:
                    raise ProjectionLimit("plugin directory type limit")
                state = _status(conn, module)
                if max(len(state["read_types"]), len(state["subscribe_types"])) > 512:
                    raise ProjectionLimit("plugin directory permission limit")
                items.append(
                    {
                        "module": module,
                        "types": [
                            dict(
                                zip(
                                    (
                                        "name",
                                        "kind",
                                        "supports_reevaluation",
                                        "requires_dependencies",
                                    ),
                                    row,
                                    strict=True,
                                )
                            )
                            for row in types
                        ],
                        **{
                            key: state[key]
                            for key in (
                                "enabled",
                                "resources_ready",
                                "ever_enabled",
                                "revision",
                                "need_recovery_decision",
                                "online",
                                "read_types",
                                "subscribe_types",
                            )
                        },
                        "status_source": "storage_management",
                    }
                )
            result = {
                "items": items,
                "next_after": rows[limit - 1][0] if len(rows) > limit else None,
            }
            if len(json.dumps(result).encode()) > 2 * 1024 * 1024:
                raise ProjectionLimit("plugin directory response limit; request a smaller page")
            return result

    def manual_feedback_event(self, fid: str):
        """Look up ONLY a published personal API extract submission without fetching a delivery.

        Use its original principal-scoped API receipt and commit sequence, not an arbitrary
        event ID or an outbox scan. Marker and task CAS remain under the ordinary write checks.
        """
        from ear_contracts import DataChanged, RawRecord

        if not is_id(fid):
            raise InvalidRequest("invalid feedback ID")
        with self._session(shared=True) as (conn, principal, reader):
            if (
                principal.module != "extraction"
                or principal.admin
                or "feedback" not in principal.subscribe_types
            ):
                raise PermissionDenied("access denied")
            principal.require_read(["feedback"])
            guard_graph(conn, principal)
            if conn.execute(
                "SELECT 1 FROM storage.module_lifecycle WHERE module=%s AND recovery_pending",
                (principal.module,),
            ).fetchone():
                raise PermissionDenied("need_recovery_decision")
            owner = conn.execute(
                "SELECT config_text FROM storage.consumers WHERE name='extraction.jobs' "
                "AND enabled AND principal_id=%s",
                (principal.id,),
            ).fetchone()
            if not owner:
                raise PermissionDenied("access denied")
            if reader.record_types([fid]).get(fid) != "feedback":
                return None
            feedback = reader.get(fid)
            if (
                not isinstance(feedback, RawRecord)
                or feedback.adapter_version != "api-v1"
                or feedback.source.channel != "api"
                or feedback.payload.get("module") != "extraction"
                or not isinstance(feedback.payload.get("command"), dict)
                or feedback.payload["command"].get("kind") != "extract"
            ):
                return None
            rows = conn.execute(
                "SELECT o.event_text FROM storage.principals p JOIN storage.idempotency i "
                "ON i.scope=('principal:' || p.id) AND i.module='api' AND i.request_id=%s "
                "JOIN storage.outbox o ON o.commit_seq=i.commit_seq AND o.ordinal=0 "
                "WHERE p.module='api' AND NOT p.admin AND o.delivered_at IS NOT NULL LIMIT 2",
                (fid,),
            ).fetchall()
            if len(rows) != 1:
                return None
            event = EVENT_ADAPTER.validate_json(rows[0][0])
            if (
                not isinstance(event, DataChanged)
                or event.writer != "api"
                or event.data_type != "feedback"
                or event.data_id != fid
                or event.root_feedback_id != fid
                or event.operation != "created"
                or event.depth != 0
                or event.additional_causes
                or event.request_event_id is not None
            ):
                return None
            cfg = json.loads(owner[0])
            authorize_event(
                principal, registry_from_db(conn), cfg, event, cfg["filters"][0].rsplit(".", 3)[0]
            )
            return event

    def call_id_occupied(self, call_id: str) -> bool:
        """Only the audit writer may check global IDs, without reading object payloads.

        Live authentication/lifecycle and the identity lookup share the admission gate.
        This is point-in-time only; it does not reserve an ID across provider execution.
        """
        if not is_id(call_id):
            raise InvalidRequest("invalid call id")
        with self._session(shared=True) as (conn, principal, _reader):
            if principal.module != "llm_gateway":
                raise PermissionDenied("access denied")
            return (
                conn.execute("SELECT 1 FROM storage.identity WHERE id=%s", (call_id,)).fetchone()
                is not None
            )

    def preflight_llm_call(self, call: LLMCallPreflight) -> LLMCallPreflight:
        call = LLMCallPreflight.model_validate(call.model_dump())
        # Unlike _read, this path NEVER reconciles management state or creates a lease.
        # Authentication, enabled lifecycle, grants and committed request share the gate.
        with self._session(shared=True) as (conn, principal, reader):
            if call.caller_module != principal.module:
                raise PermissionDenied("access denied")
            registry = registry_from_db(conn)
            row = conn.execute(
                "SELECT event_text FROM storage.outbox WHERE event_id=%s",
                (call.request_event_id,),
            ).fetchone()
            event = EVENT_ADAPTER.validate_json(row[0]) if row else None
            request = event if isinstance(event, ReevaluationRequested) else None

            def authorized_record(id: str, version: int | None = None) -> Record | None:
                # Check actual types too, not merely caller-declared cause types.
                principal.require_read(reader.record_types([id]).values())
                record = reader.get(id) if version is None else reader.get_version(id, version)
                principal.require_read(record_input_types(record, registry))
                return record

            return validate_preflight(
                call,
                module=principal.module,
                registry=registry,
                request=request,
                get=authorized_record,
                get_version=authorized_record,
                require_read=principal.require_read,
            )

    def _read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        # These ID-based paths may reconcile management results after authorization.
        # Select before BEGIN; never upgrade a shared lock or split the transaction.
        from ear_storage.management import RESULT

        reconcile = method in {"get", "get_system_record", "system_history", "get_many"} or (
            method in {"query", "count"} and args[0].data_type == RESULT
        )
        with self._session(shared=not reconcile) as (conn, principal, reader):
            if method in GRAPH_READS:
                guard_graph(conn, principal)

            def visible(ids: Sequence[str]) -> set[str]:
                return {
                    id
                    for id, dtype in reader.record_types(ids).items()
                    if dtype in principal.read_types
                }

            if method == "get_reevaluation_result":
                row = conn.execute(
                    "SELECT result_type FROM storage.request_completions WHERE event_id=%s",
                    (args[0],),
                ).fetchone()
                if row is None or row[0] not in principal.read_types:
                    return None
            elif method == "type_revision":
                principal.require_read([args[0]])
                if args[0] not in registry_from_db(conn).data_types:
                    raise PermissionDenied("access denied")
            elif method in {"query", "count"}:
                query = args[0]
                principal.require_read([query.data_type])
                if query.unreferenced_by is not None:
                    principal.require_read([query.unreferenced_by[0]])
            elif method == "is_processed":
                if not can_use_consumer(conn, principal, args[0]):
                    return False
            elif method == "get_many":
                args = (list(visible(args[0])),)
            elif method == "stale_dependencies":
                allowed = visible(args[0])
                args = ([id for id in args[0] if id in allowed],)
            elif not visible([args[0]]):
                return [] if method in {"history", "system_history", "dependents_of"} else None
            # Live management status must not remain pending after a worker's
            # final nack/lease crash. Snapshots deliberately retain their snapshot.
            from ear_storage.management import RESULT, ManagementProcessor

            if RESULT in principal.read_types:
                if method in {"query", "count"} and args[0].data_type == RESULT:
                    ManagementProcessor(self._backend).reconcile(conn)
                elif method in {"get", "get_system_record", "system_history"}:
                    ManagementProcessor(self._backend).reconcile(conn, args[0])
                elif method == "get_many":
                    for rid in args[0]:
                        ManagementProcessor(self._backend).reconcile(conn, rid)
            reader.read_types = principal.read_types
            result = getattr(reader, method)(*args, **kwargs)
            self._authorize_trace_result(principal, registry_from_db(conn), result)
            if method == "dependency_set" and result is not None:
                # Never pretend a redacted set is complete (especially an empty set).
                principal.require_read(edge.depends_on.data_type for edge in result.dependencies)
            elif method in {"dependents_of", "stale_dependencies"} and result is not None:
                result = [
                    edge
                    for edge in result
                    if edge.dependent.data_type in principal.read_types
                    and edge.depends_on.data_type in principal.read_types
                ]
            return result

    @staticmethod
    def _authorize_trace_result(principal, registry, result) -> None:
        values = (
            result.items
            if isinstance(result, Page)
            else result.values()
            if isinstance(result, dict)
            else result
            if isinstance(result, list)
            else (result,)
        )
        for value in values:
            principal.require_read(record_input_types(value, registry))

    def write(
        self, ops: Sequence[WriteOp], context: Context, *, request_id: str | None = None
    ) -> WriteResult:
        request_id = new_id() if request_id is None else request_id
        if not is_id(request_id):
            raise InvalidRequest("invalid request_id")
        limits = self._backend.limits
        ops = tuple(ops)
        if len(ops) > limits.max_batch_ops:
            raise ProjectionLimit("batch operation limit exceeded")
        text = encode_request(ops, context)
        if len(text.encode()) > limits.max_request_bytes:
            raise ProjectionLimit("request byte limit exceeded")
        ops, context = decode_request(text)
        digest = hashlib.sha256(text.encode()).hexdigest()
        with self._session(shared=False, allow_recording_publish=True) as (conn, principal, reader):
            scoped_recording = self._recording_publish_policy.scoped(principal)
            if scoped_recording:

                def read_recording_anchor(audio_id: str) -> SequentialRecord | None:
                    row = reader.get(audio_id)
                    if not isinstance(row, SequentialRecord) or row.data_type != "audio_ref":
                        return None
                    upstream = row.payload.get("upstream")
                    capture_id = upstream.get("capture_id") if isinstance(upstream, dict) else None
                    if not is_id(capture_id):
                        return None
                    proof = conn.execute(
                        "SELECT result_text FROM storage.idempotency "
                        "WHERE scope=%s AND request_id=%s AND module=%s",
                        ("recording_publish:" + principal.id, capture_id, principal.module),
                    ).fetchone()
                    if proof is None:
                        return None
                    result = decode_result(proof[0])
                    if not result.ok or len(result.results) != 1:
                        return None
                    ack = result.results[0]
                    if (ack.outcome, ack.index, ack.id, ack.data_type) != (
                        "written",
                        0,
                        audio_id,
                        "audio_ref",
                    ):
                        return None
                    return row

                self._recording_publish_policy.authorize_batch(
                    principal, ops, context, request_id, read_anchor=read_recording_anchor
                )
            from ear_storage.management import attach_feedback, prepare_feedback

            # Scheduler state is executable input to a more privileged worker.
            # Authenticate its writer before mutation OR idempotent receipt replay;
            # no payload/schema/diagnostic exception can confer that authority.
            if any(
                isinstance(op, PutSystemRecord) and op.data_type == "propagation_record"
                for op in ops
            ):
                authorize_propagation_write(conn, principal)
            for op in ops:
                if isinstance(op, PublishReevaluation):
                    authorize_publication(conn, principal, op, context)
            prepare_feedback(conn, principal, ops)
            from ear_storage.history import guard_submission

            guard_submission(conn, principal, ops, context)
            for op in ops:
                if isinstance(op, MarkProcessed):
                    recovery = conn.execute(
                        "SELECT recovery_pending FROM storage.module_lifecycle WHERE module=%s",
                        (principal.module,),
                    ).fetchone()
                    if recovery and recovery[0]:
                        from ear_storage.history_scheduler import linked_submission

                        if not linked_submission(conn, principal, op.event_id) or not any(
                            isinstance(item, FinishReevaluation)
                            and item.result.request_event_id == op.event_id
                            for item in ops
                        ):
                            raise PermissionDenied("need_recovery_decision")
                    owner = conn.execute(
                        "SELECT principal_id,enabled,config_text FROM storage.consumers "
                        "WHERE name=%s",
                        (op.consumer,),
                    ).fetchone()
                    if owner is None:
                        reserved = conn.execute(
                            "SELECT principal_id FROM storage.consumer_identities WHERE name=%s",
                            (op.consumer,),
                        ).fetchone()
                        if reserved is None or reserved[0] != principal.id:
                            raise PermissionDenied("access denied")
                        event = conn.execute(
                            "SELECT event_text FROM storage.outbox WHERE event_id=%s",
                            (op.event_id,),
                        ).fetchone()
                        if event is None:
                            if _adopted_marker_replay(conn, principal, op, request_id, digest):
                                continue
                            raise PermissionDenied("access denied")
                        registry = registry_from_db(conn)
                        kinds = ["data_changed", "reevaluation_requested"]
                        prefix = "ear.events"
                        cfg = {
                            "event_types": kinds,
                            "filters": approved_filters(principal, registry, kinds, prefix),
                        }
                        authorize_event(
                            principal, registry, cfg, EVENT_ADAPTER.validate_json(event[0]), prefix
                        )
                    else:
                        if owner[0] != principal.id or not owner[1]:
                            raise PermissionDenied("access denied")
                        from ear_storage.history_scheduler import linked_submission

                        assigned = linked_submission(conn, principal, op.event_id) and any(
                            isinstance(item, FinishReevaluation)
                            and item.result.request_event_id == op.event_id
                            for item in ops
                        )
                        event = conn.execute(
                            "SELECT event_text FROM storage.outbox WHERE event_id=%s "
                            "AND (delivered_at IS NOT NULL OR %s)",
                            (op.event_id, assigned),
                        ).fetchone()
                        if event is None:
                            if _adopted_marker_replay(conn, principal, op, request_id, digest):
                                continue
                            raise PermissionDenied("access denied")
                        # Recheck current rights for the marker in the business transaction too.
                        cfg = json.loads(owner[2])
                        prefix = cfg["filters"][0].rsplit(".", 3)[0]
                        authorize_event(
                            principal,
                            registry_from_db(conn),
                            cfg,
                            EVENT_ADAPTER.validate_json(event[0]),
                            prefix,
                        )
            required = _write_permissions(principal, reader, registry_from_db(conn), ops, context)
            try:
                result = PostgresClient(self._backend, principal.module)._write_locked(
                    conn,
                    ops,
                    context,
                    request_id,
                    digest,
                    scope=("recording_publish:" if scoped_recording else "principal:")
                    + principal.id,
                    required_types=required,
                    authorize_replay=principal.require_read,
                    after_write=require_new_batch
                    if scoped_recording
                    else lambda result: attach_feedback(
                        conn, self._backend, principal, ops, result
                    ),
                )
            except PermissionDenied:
                raise PermissionDenied("access denied") from None
            except InvalidRequest:
                # Validator diagnostics can contain foreign owners, ids or payload values.
                raise InvalidRequest("invalid write request") from None
            if result.conflict is not None:
                conflict = result.conflict
                # Only this read-authorized CAS may expose the current revision, never the text.
                details = {}
                if conflict.reason == "version_mismatch" and isinstance(
                    ops[conflict.index], EditTranscriptText
                ):
                    details["current_version"] = conflict.details["current_version"]
                result = replace(
                    result,
                    conflict=Conflict(
                        conflict.index, conflict.reason, "write conflict", details=details
                    ),
                )
            return result

    def list_history_reevaluations(self, job_id=None, *, limit=50, cursor=None):
        from ear_storage.history_scheduler import list_reevaluations

        return list_reevaluations(self, job_id, limit=limit, cursor=cursor)

    def claim_history_assignment(self, job_id, *, consumer):
        from ear_storage.history_scheduler import claim_assignment

        return claim_assignment(self, job_id, consumer=consumer)

    def attach_history_request(self, job_id, item_id, request_event_id):
        from ear_storage.history_scheduler import attach

        return attach(self, job_id, item_id, request_event_id)

    def create_snapshot(
        self, *, ttl_seconds: int | None = None, profile: SnapshotProfile | None = None
    ) -> SnapshotLease:
        """Create and commit before returning; descriptor.to_json() is transport-ready."""
        with self._session(shared=False) as (conn, principal, _reader):
            return create_lease(
                conn, principal, self._snapshot_limits, ttl_seconds, profile=profile
            )

    @contextmanager
    def _lease_session(self, snapshot_id: str, *, shared: bool):
        try:
            with self._session(shared=shared) as (conn, principal, _reader):
                conn.execute("SET LOCAL transaction_timeout = '30s'")
                validate_lease(conn, principal, snapshot_id)
                yield conn, principal
        except AuthenticationError:
            raise SnapshotUnavailable("snapshot unavailable") from None

    def read_snapshot(self, snapshot_id: str) -> SnapshotReader:
        """Return a handle, not a cached authorized reader; every method revalidates."""
        with self._lease_session(snapshot_id, shared=True):
            pass
        return SnapshotReader(self, snapshot_id)

    def release_snapshot(self, snapshot_id: str) -> None:
        """Only the active owner may release an unexpired lease; otherwise generic denial."""
        with self._lease_session(snapshot_id, shared=False) as (conn, _principal):
            conn.execute("DELETE FROM storage.snapshot_leases WHERE snapshot_id=%s", (snapshot_id,))

    @contextmanager
    def snapshot(self) -> Iterator[SnapshotReader]:
        lease = self.create_snapshot()
        try:
            yield self.read_snapshot(lease.snapshot_id)
        finally:
            # Revoked/expired leases are reclaimed by deployment-only sweeping.
            with suppress(PermissionDenied):
                self.release_snapshot(lease.snapshot_id)

    def subscribe(self, *args, **kwargs):
        raise NotImplementedError("P2 authorized remote subscription is not yet implemented")


class SnapshotReader(AuthorizedReaderMethods):
    """Lease-bound Reader. No open connection, transaction or cached data between calls."""

    @property
    def registry(self) -> Registry:
        return self._client.registry

    def __init__(self, client: AuthenticatedClient, snapshot_id: str) -> None:
        self._client, self.snapshot_id = client, snapshot_id

    def _read(self, method: str, *args: Any, **kwargs: Any) -> Any:
        with self._client._lease_session(self.snapshot_id, shared=True) as (conn, principal):
            operation = (
                (method, args) if not kwargs and os.getenv("EAR_ATTR_SCOPED_READS") == "1" else None
            )
            reader = load_reader(
                conn,
                principal,
                self.snapshot_id,
                self._client._snapshot_limits,
                operation=operation,
            )
            result = reader.authorized_read(method, *args, **kwargs)
            validate_lease(conn, principal, self.snapshot_id)
            return result
