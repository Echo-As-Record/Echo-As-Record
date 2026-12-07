"""Capture-scoped durable handoff of already processed old Ear Evidence (v1)."""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import replace
from datetime import UTC
from typing import Any, BinaryIO, Literal

from ear_collect_legacy.ear_api import Capture, CaptureEvidence, SpeakerResolution
from ear_collect_legacy.selection import validate_capture_id
from ear_collect_legacy.source import (
    AudioLocator,
    HttpEarSource,
    SourceProtocolError,
    embedding_document,
    matched_captures,
)
from ear_contracts import format_utc
from ear_contracts.source_material import IDENTIFIER, Material
from ear_materials import (
    Delivery,
    Inbox,
    InvalidPayload,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
    Receipt,
    Route,
)
from ear_preprocessing_support.publish import Ingested, append_capture_batch
from ear_storage_client import InvalidRequest, StorageClient
from ear_storage_client.engine import canonical_json
from ear_storage_client.wire import load_json

from ear_adapter._audio_config import AdapterConfig
from ear_adapter.convert import Blocked, Waiting, audio_ref_id, capture_records, readiness
from ear_adapter.runtime import new_context_records, require_read_access

KIND = "legacy_ear_evidence"
VERSION = 1
MAX_BYTES = 16 << 20
_MAX_EMBEDDING_BYTES = 256 << 10
_MAX_EMBEDDINGS = 256
_CONTEXT_TYPES = frozenset({"capture", "sensor_observation", "context_snapshot", "context_event"})


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")


def _material(capture: Capture, evidence: CaptureEvidence, payload: bytes) -> Material:
    end = capture.ended_at or evidence.ended_at
    return Material(
        kind=KIND,
        version=VERSION,
        material_id=_digest(payload),
        # Legacy IDs may be opaque Unicode; preserve the exact ID inside Evidence.
        capture_id=_digest(capture.capture_id.encode()),
        captured_at=format_utc(capture.started_at.astimezone(UTC)),
        ended_at=format_utc(end.astimezone(UTC)) if end else None,
        media_type="application/json",
    )


def _embedding_ids(evidence: CaptureEvidence) -> set[str]:
    ids = [
        validate_capture_id(r.resolution_id)
        for r in evidence.of_type("speaker_resolution", SpeakerResolution)
        if r.embedding_ref is not None
    ]
    if len(ids) > _MAX_EMBEDDINGS or len(ids) != len(set(ids)):
        raise SourceProtocolError()
    return set(ids)


class LegacyMaterialHandoff:
    """One trusted source/Storage pairing; callers explicitly select each capture."""

    def __init__(
        self, inbox: Inbox, source_id: str, storage: StorageClient, config: AdapterConfig
    ) -> None:
        validate_source_id(source_id)
        self.inbox = inbox
        self.source_id = source_id
        self.storage = storage
        if config.collection_channel_id not in (None, source_id):
            raise MaterialRejected("legacy material collection channel binding mismatch")
        self.config = replace(config, collection_channel_id=source_id)
        require_read_access(storage)

    def _target(self, capture_id: str) -> str:
        validate_capture_id(capture_id)
        # deliver_once selects only by target. Never drain a shared legacy target.
        return "legacy_" + _digest(_json([self.source_id, capture_id]))[:40]

    def accept(
        self, capture_id: str, source: HttpEarSource
    ) -> Receipt | Literal["unchanged", "waiting", "blocked"]:
        target = self._target(capture_id)
        raw, evidence = source.read_capture_document(capture_id, max_bytes=MAX_BYTES)
        try:
            captures = matched_captures(evidence, capture_id)
            context_only = (
                len(captures) == 1
                and self.storage.get(audio_ref_id(captures[0], self.config)) is not None
            )
            if context_only:
                capture = captures[0]
                if not new_context_records(
                    evidence, capture, storage=self.storage, config=self.config
                ):
                    return "unchanged"
                # Keep source fields for the capture and its raw contexts, not stale
                # audio-stage outputs or run metadata that don't affect this delivery.
                raw = {
                    "capture_id": raw["capture_id"],
                    "started_at": raw["started_at"],
                    "ended_at": raw.get("ended_at"),
                    "evidence": [
                        item
                        for item, parsed in zip(raw["evidence"], evidence.evidence, strict=True)
                        if parsed.ref.type in _CONTEXT_TYPES
                    ],
                }
                embedding_ids: set[str] = set()
            else:
                state = readiness(evidence)
                if isinstance(state, Waiting):
                    return "waiting"
                if isinstance(state, Blocked):
                    return "blocked"
                capture = state.capture
                embedding_ids = _embedding_ids(evidence)

            embeddings: dict[str, Any] = {}
            envelope = {
                "adapter_version": self.config.adapter_version,
                "context_only": context_only,
                "evidence": raw,
                "embeddings": embeddings,
            }
            size = len(_json(envelope))
            for resolution_id in sorted(embedding_ids):
                overhead = len(_json(resolution_id)) + 1 + bool(embeddings)
                budget = MAX_BYTES - size - overhead
                if budget < 1:
                    raise MaterialRejected("legacy material exceeds size limit")
                document = source.read_embedding_document(
                    capture_id, resolution_id, max_bytes=min(budget, _MAX_EMBEDDING_BYTES)
                )
                size += overhead + len(_json(document))
                if size > MAX_BYTES:
                    raise MaterialRejected("legacy material exceeds size limit")
                embeddings[resolution_id] = document
            payload = _json(envelope)
            if len(payload) > MAX_BYTES:
                raise MaterialRejected("legacy material exceeds size limit")
            material = _material(capture, evidence, payload)
        except (InvalidRequest, MaterialRejected):
            raise
        except (ValueError, OverflowError, RecursionError):
            raise SourceProtocolError() from None

        policy = Policy(
            [
                Route(
                    source=self.source_id,
                    kind=KIND,
                    versions=(VERSION,),
                    target=target,
                    max_bytes=MAX_BYTES,
                )
            ]
        )
        return self.inbox.accept(self.source_id, material, io.BytesIO(payload), policy)

    def deliver_once(
        self, capture_id: str, locator: AudioLocator
    ) -> Literal["idle", "busy", "dispatched", "rejected"]:
        target = self._target(capture_id)

        def handle(job: Delivery, stream: BinaryIO) -> None:
            if (
                job.source != self.source_id
                or (job.material.kind, job.material.version) != (KIND, VERSION)
                or job.material.capture_id != _digest(capture_id.encode())
            ):
                # Never acknowledge or reject a foreign job (e.g. a misconfigured route).
                raise MaterialUnavailable("legacy material has a different source or capture")
            self._deliver(capture_id, job.material, stream, locator)

        return self.inbox.deliver_once(target, handle)

    def _deliver(
        self, capture_id: str, material: Material, stream: BinaryIO, locator: AudioLocator
    ) -> None:
        try:
            payload = stream.read(MAX_BYTES + 1)
            if len(payload) > MAX_BYTES:
                raise ValueError
            data = load_json(payload)
            if not isinstance(data, dict) or set(data) != {
                "adapter_version",
                "context_only",
                "evidence",
                "embeddings",
            }:
                raise ValueError
            if data["adapter_version"] != self.config.adapter_version:
                raise MaterialUnavailable("legacy material adapter version differs")
            context_only = data["context_only"]
            raw_embeddings = data["embeddings"]
            if type(context_only) is not bool or not isinstance(raw_embeddings, dict):
                raise ValueError
            raw = data["evidence"]
            if context_only:
                if not isinstance(raw, dict) or set(raw) != {
                    "capture_id",
                    "started_at",
                    "ended_at",
                    "evidence",
                }:
                    raise ValueError
                raw = {**raw, "analyzable": False, "availability": []}
            evidence = CaptureEvidence.model_validate(raw)
            [capture] = matched_captures(evidence, capture_id)
            if _material(capture, evidence, payload) != material:
                raise ValueError
            if context_only:
                if raw_embeddings or any(
                    item.ref.type not in _CONTEXT_TYPES for item in evidence.evidence
                ):
                    raise ValueError
            elif isinstance(readiness(evidence), (Blocked, Waiting)) or (
                raw_embeddings.keys() != _embedding_ids(evidence)
            ):
                raise ValueError
        except (SourceProtocolError, ValueError, OverflowError, RecursionError):
            raise InvalidPayload("invalid legacy evidence material") from None

        # The audio reference is the atomic-import marker. Replaying after a lost ack,
        # or a newer Evidence revision, never imports audio a second time.
        imported = self.storage.get(audio_ref_id(capture, self.config)) is not None
        if context_only and not imported:
            raise MaterialUnavailable("legacy context requires the existing audio import")
        try:
            if imported:
                records = new_context_records(
                    evidence, capture, storage=self.storage, config=self.config
                )
                if not records:
                    return
            else:
                # Existing no-follow locator; no remote read, audio transfer or recognition.
                audio_file = locator.locate(capture)
                if audio_file is None:
                    raise MaterialUnavailable("legacy audio is not available")
                embeddings = {
                    key: embedding_document(value, capture_id, key)
                    for key, value in raw_embeddings.items()
                }
                records = capture_records(
                    evidence, audio_file=audio_file, embeddings=embeddings, config=self.config
                )
        except InvalidRequest:
            raise  # A Storage failure isn't a bad material.
        except (SourceProtocolError, ValueError, OverflowError, RecursionError):
            raise InvalidPayload("invalid legacy evidence material") from None

        outcome = append_capture_batch(
            capture_id, records, storage=self.storage, include_conflict_reason=False
        )
        if not isinstance(outcome, Ingested):
            # Return normally only if the atomic write succeeded or there was nothing new.
            raise MaterialUnavailable("legacy evidence Storage write not confirmed")


def validate_source_id(source_id: str) -> None:
    if re.fullmatch(IDENTIFIER, source_id) is None:
        raise MaterialRejected("invalid legacy material source")
