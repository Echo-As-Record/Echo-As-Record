"""Feedback admission, bounded historical preview and truthful result projection."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from ear_contracts import (
    DEFAULT_REGISTRY,
    NewRawRecord,
    RawRecord,
    SemanticRecord,
    Source,
    SystemRecord,
)
from ear_contracts.optional_sources import CHAT_TYPES
from ear_extraction.attribution_reads import DOMAINS, relation_for, relations_for
from ear_extraction.domain import Interval
from ear_storage_client import AppendRaw, Context, Query, TimeRange
from ear_storage_client.protocol import Reader
from ear_storage_client.remote import RemoteStorageClient

from ear_api.attribution_results import INTEGRATION, attribution_status
from ear_api.config import Binding
from ear_api.models import FeedbackInput
from ear_api.upstream import GatewayError

# The registry has no management flag; plugin feedback belongs to management APIs.
MANAGEMENT_TYPES = frozenset({"plugin_management_feedback"})

# Registered raw types that stay OUT of the generic record routes until a product decision
# admits them. Chat records hold whole private conversations plus adapter extras (reasoning,
# tool output, private-volume file references), so the registry-derived allowlist below must
# not widen to them silently. Admitting them is a deliberate change: remove them here, extend
# the allowlist test, and decide what a viewer may show of them.
UNBROWSABLE_TYPES = frozenset(CHAT_TYPES)

# Static core addition until the shipped core_mvp_registry profile is available.
# This is NOT runtime registry discovery and never admits any plugin types.
CORE_MVP_BUSINESS_ADDITIONS = frozenset({"rule_selection"})

# Use only the shipped core registry, as MemoryStorage does by default.
# Fetching /v1/registry or admitting dynamic plugin types is a future option
# requiring a product decision, not part of business browsing today.
BUSINESS_TYPES = (
    frozenset(
        name
        for name, spec in DEFAULT_REGISTRY.data_types.items()
        if name in DEFAULT_REGISTRY.core_types
        and spec.kind in {"raw_record", "semantic", "rule"}
        and name not in MANAGEMENT_TYPES
        and name not in UNBROWSABLE_TYPES
    )
    | CORE_MVP_BUSINESS_ADDITIONS
)


def record_type_matches(reader: Reader, requested: str, record) -> bool:
    if record.data_type == requested:
        return True
    if requested != "attribution" or not isinstance(record, SemanticRecord):
        return False
    # Imported old links are aliases for this authorized ID only. No scan,
    # account switch, second credential, name-based lookup, or fallback query.
    for entity, (owner, relation) in DOMAINS.items():
        if record.data_type == relation:
            return record.writer == owner and relation_for(reader.registry, entity) == relation
    return False


def feedback_identity(subject: str, request_id: str) -> tuple[str, datetime]:
    # Preserve UUIDv7 time; domain-separate principals. No clock, randomness, or
    # mutable server state in the envelope, so byte-identical replay survives restart.
    raw = UUID(request_id).int
    timestamp = raw >> 80
    digest = int.from_bytes(
        hashlib.sha256(("ear-api-feedback-v1:" + subject + ":" + request_id).encode()).digest()[:10]
    )
    value = timestamp << 80 | (digest & ((1 << 76) - 1)) | (7 << 76)
    value = (value & ~(3 << 62)) | (2 << 62)
    return str(UUID(int=value)), datetime.fromtimestamp(timestamp / 1000, tz=UTC)


def storage_attribution_mode(client: RemoteStorageClient):
    # No writer ID is accepted on the public wire. The authenticated storage
    # endpoint identifies the deployment; its filtered registry is not a list
    # of all installed types. Old endpoints require *positive* registry proof.
    registry, mode = client.registry_metadata()
    if mode is None:
        if relations_for(registry) != ("attribution", "attribution") or any(
            r in registry.core_types for _, r in DOMAINS.values()
        ):
            raise GatewayError(503, "attribution_profile_unavailable")
        mode = "legacy"
    if mode not in ("legacy", "split"):
        raise GatewayError(503, "attribution_profile_unavailable")
    return registry, mode


def attribution_owner(
    client: RemoteStorageClient, command: dict[str, Any], *, historical: NewRawRecord | None = None
) -> str | None:
    registry, mode = storage_attribution_mode(client)
    if mode == "legacy":
        return "attribution"  # preserve the exact envelope/fingerprint of historical requests
    # A sealed import can contain already accepted legacy feedback. Return its
    # acknowledgement only on exact immutable-envelope equality; never append
    # another command (or re-route it) merely to replay that old request.
    if historical is not None:
        prior = client.get(historical.id)
        if (
            isinstance(prior, RawRecord)
            and prior.data_type == "feedback"
            and prior.payload.get("module") == "attribution"
        ):
            fields = historical.model_dump(mode="json")
            if prior.model_dump(mode="json", include=set(fields)) != fields:
                raise GatewayError(409, "feedback_replay_conflict")
            return None
    kind = command["kind"]
    if kind == "reattribute_range":
        # No subject and no owning domain; never broadcast a single command to two writers.
        raise GatewayError(422, "unsupported_command")
    subject_ids = (
        command["gps_ids"]
        if kind == "create_place"
        else [command["subject_id"]]
        if command.get("subject_id")
        else []
    )
    target_ids = [
        command[k] for k in ("target_id", "previous_target_id", "new_target_id") if command.get(k)
    ]
    ids = list(dict.fromkeys([*subject_ids, *target_ids]))
    # get_many is one authorized read at a single consistency point: no
    # account-wide snapshot or per-ID fallback for a bounded feedback request.
    rows = client.get_many(ids)
    domains: set[str] = set()
    for identifier in ids:
        record = rows.get(identifier)
        if record is None or record.id != identifier:
            raise GatewayError(404, "not_found")
        dtype = record.data_type
        if dtype not in registry.core_types:
            raise GatewayError(422, "attribution_target_mismatch")
        if identifier in subject_ids:
            if dtype not in ("voiceprint", "gps_point") or (
                kind == "create_place" and dtype != "gps_point"
            ):
                raise GatewayError(422, "attribution_target_mismatch")
            domains.add("person" if dtype == "voiceprint" else "place")
        if identifier in target_ids:
            if not isinstance(record, SemanticRecord) or dtype not in DOMAINS:
                raise GatewayError(422, "attribution_target_mismatch")
            domains.add(dtype)
    if len(domains) != 1:
        raise GatewayError(422, "attribution_target_mismatch")
    domain = domains.pop()
    owner, relation = DOMAINS[domain]
    if relation_for(registry, domain) != relation:
        raise GatewayError(503, "attribution_profile_unavailable")
    return owner


def submit_feedback(
    client: RemoteStorageClient,
    binding: Binding,
    body: FeedbackInput,
) -> dict[str, Any]:
    command = body.normalized_command()
    fid, when = feedback_identity(binding.subject, body.request_id)
    payload: dict[str, Any] = {"module": body.module, "command": command}
    # Persisted compatibility envelope: changing this legacy marker changes the
    # canonical request fingerprint and breaks replay of already accepted writes.
    if body.module != "extraction":
        payload["integration"] = "pending_contract"
    raw = NewRawRecord(
        id=fid,
        data_type="feedback",
        event_start=when,
        event_end=when,
        source=Source(device="api_" + binding.subject, channel="api", user="default"),
        adapter_version="api-v1",
        dedup_key=binding.subject + ":" + body.request_id,
        payload=payload,
    )
    owner = (
        attribution_owner(client, command, historical=raw)
        if body.module == "attribution"
        else body.module
    )
    if owner is not None:
        if owner != body.module:
            raw = raw.model_copy(update={"payload": {**payload, "module": owner}})
        result = client.write([AppendRaw(raw)], Context.feedback(fid), request_id=fid).check()
        if len(result.results) != 1 or result[0].id != fid:
            raise GatewayError(503, "acceptance_unknown_replay_identical_request")
    # Projection support (including create_place) is not worker deployment or
    # liveness. Admission always stays pending and does not probe/expand grants.
    return {
        "status": "accepted",
        "feedback_id": fid,
        "root_feedback_id": fid,
        "business_status": "pending",
        "integration": (
            "existing_command"
            if body.module == "extraction"
            else INTEGRATION
            if body.module == "attribution"
            else "pending_contract"
        ),
    }


def feedback_status(client: RemoteStorageClient, fid: str) -> dict[str, Any]:
    record = client.get(fid)
    if not isinstance(record, RawRecord) or record.data_type != "feedback" or record.id != fid:
        raise GatewayError(404, "not_found")
    result: dict[str, Any] = {
        "feedback_id": fid,
        "status": "pending",
        "completion_source": None,
        "status_scope": "feedback_processing_not_external_execution",
        # Stored integration is a legacy request field, not public result metadata.
        "integration": (
            "existing_command"
            if record.payload.get("module") == "extraction"
            else "pending_contract"
        ),
    }
    if record.payload.get("module") in (
        "attribution",
        "recording_attribution",
        "location_attribution",
    ):
        result.update(attribution_status(client, record))
        return result
    if record.payload.get("module") != "extraction":
        return result
    runs = client.query(Query("extraction_run", where={"root_feedback_id": fid}, limit=2))
    if len(runs.items) != 1 or runs.next_cursor is not None:
        return result
    run = runs.items[0]
    state = run.payload.get("status")
    if state in {
        "queued",
        "running",
        "retry_wait",
        "waiting_attribution",
        "succeeded",
        "blocked",
        "failed",
    }:
        result.update(status=state, completion_source="extraction_run", run_id=run.id)
    # Never call is_processed: admission/MarkProcessed is NOT business completion.
    return result


def preview_reextract(reader: Reader, interval: Interval) -> dict[str, Any]:
    remaining = 1000

    def scan(dtype: str, time: TimeRange | None = None) -> list[SemanticRecord]:
        nonlocal remaining
        records: list[SemanticRecord] = []
        cursor = None
        for _ in range(11):
            page = reader.query(Query(dtype, time=time, limit=100, cursor=cursor))
            remaining -= len(page.items)
            if remaining < 0:
                raise GatewayError(413, "preview_too_large")
            records.extend(r for r in page.items if isinstance(r, SemanticRecord))
            cursor = page.next_cursor
            if cursor is None:
                return records
        raise GatewayError(413, "preview_too_large")

    activities = scan("activity", TimeRange(interval.start, interval.end))
    for activity in activities:
        if (
            activity.event_start is None
            or activity.event_end is None
            or (activity.event_start < interval.start or activity.event_end > interval.end)
        ):
            raise GatewayError(409, "select_full_activity")
    ids = {a.id for a in activities}
    artifacts = [r for r in scan("artifact") if r.payload.get("activity_id") in ids]
    artifact_ids = {a.id for a in artifacts}
    suggestions = [
        r
        for r in scan("action_suggestion")
        if r.payload.get("artifact_id") in artifact_ids and r.payload.get("state") == "pending"
    ]
    # Identical to ④'s current preview algorithm, within a single bounded snapshot.
    modified = {
        r.payload["activity_id"] for r in artifacts if r.version > 1 or r.payload.get("manual")
    }
    return {
        "versions": {r.id: r.version for r in [*activities, *artifacts, *suggestions]},
        "modified_activities": len(modified),
    }


def management_result(record: SystemRecord) -> dict[str, Any]:
    allowed = {
        "feedback_id",
        "request_id",
        "module",
        "action",
        "status",
        "stage",
        "error_code",
        "enabled",
        "resources_ready",
        "ever_enabled",
        "revision",
        "need_recovery_decision",
        "read_types",
        "subscribe_types",
        "history_job_id",
        "history_execution_status",
        "recovery_feedback_id",
        "target_feedback_id",
        "credential_claim_required",
    }
    import re

    payload = {k: v for k, v in record.payload.items() if k in allowed}
    if payload.get("error_code") is not None and (
        not isinstance(payload["error_code"], str)
        or re.fullmatch(r"[a-zA-Z0-9_]{1,100}", payload["error_code"]) is None
    ):
        payload["error_code"] = "management_failed"
    payload["online"] = None
    return {
        "id": record.id,
        "data_type": record.data_type,
        "revision": record.revision,
        "updated_at": record.updated_at.isoformat().replace("+00:00", "Z"),
        "payload": payload,
    }
