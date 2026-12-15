"""Bindings from the recording spool worker to the native adapter and storage SDK."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import BinaryIO, Literal

from ear_contracts import format_utc
from ear_contracts.native_audio import deterministic_id
from ear_contracts.sequential import NewSequentialRecord
from ear_recording_contracts.native_audio import RecordingPhase, stage_request_id
from ear_storage_client import (
    AppendRaw,
    Context,
    InvalidRequest,
    PermissionDenied,
    StorageClient,
    WriteOp,
)
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import AuthenticationError, CommitUnknown, ResourceLimit
from ear_storage_client.wire import decode_request, encode_request, fingerprint

from ear_adapter._audio import FileRef
from ear_adapter._audio_config import AdapterConfig
from ear_adapter.native_channels import CaptureInput
from ear_adapter.native_pipeline import RecognitionProvider
from ear_adapter.native_sequential import prepare_spool_records
from ear_adapter.recording_envelope import RECORDING_PREPROCESSOR, channel_token
from ear_adapter.recording_intake import (
    DECODED_END_KEY,
    PUBLISHED_AUDIO_REF_KEY,
    PublicationRejected,
    RecordingDurationMismatch,
    RecordingJob,
    media_end_tolerance,
)

_DERIVED_AUDIO_TYPES = {"transcript_segment", "local_speaker", "voiceprint", "ambient_sound"}


@dataclass(frozen=True, slots=True)
class NativeRecordingPreparation:
    """Pure recognition/conversion callback for RecordingWorker.run_one.

    Intake binds the authenticated channel to the durable job before the worker claims it.
    The start comes from intake; the end always comes from decoded
    media. Supply scoped normalization to reuse the samples in recognition, or
    a trusted duration callback that validates the media. A supplied phone end
    is only an assertion against the decoded end.
    """

    provider: RecognitionProvider
    config: AdapterConfig
    duration: Callable[[RecordingJob, BinaryIO], timedelta] | None = None
    normalized_duration: (
        Callable[[RecordingJob, BinaryIO], AbstractContextManager[timedelta]] | None
    ) = field(default=None, kw_only=True)

    def __call__(
        self,
        job: RecordingJob,
        audio: BinaryIO,
        *,
        phase: Literal["anchor", "speech", "ambient"] | None = None,
    ) -> dict[str, object]:
        start = datetime.fromisoformat(job.started_at)
        span: AbstractContextManager[timedelta]
        if self.normalized_duration is not None:
            span = self.normalized_duration(job, audio)
        elif self.duration is not None:
            span = nullcontext(self.duration(job, audio))
        else:
            raise ValueError("recording duration probe required")
        with span as duration:
            if not isinstance(duration, timedelta) or duration <= timedelta(0):
                raise ValueError("invalid recording duration")
            end = start + duration
            if job.ended_at is not None and (
                abs(datetime.fromisoformat(job.ended_at) - end)
                > media_end_tolerance(job.collection_channel_id, job.media_type)
            ):
                raise RecordingDurationMismatch("recording end does not match decoded media")
            capture = CaptureInput(
                capture_id=job.id,
                group_id=job.id,
                record_id=job.id,
                device_id=channel_token(job.collection_channel_id),
                started_at=start,
                ended_at=end,
                media_type=job.media_type,
                file_ref=FileRef(job.relative_path, job.sha256, job.size),
            )
            gaps: list[tuple[datetime, datetime]] = []
            records = prepare_spool_records(
                capture,
                audio,
                provider=self.provider,
                gaps=gaps if phase != "ambient" else None,
                phase=phase,
                config=self.config,
                collection_channel_id=job.collection_channel_id,
            )
        return {
            DECODED_END_KEY: format_utc(end),
            **(
                {"recognition_gaps": [[format_utc(a), format_utc(b)] for a, b in gaps]}
                if gaps
                else {}
            ),
            PUBLISHED_AUDIO_REF_KEY: records[0].id,
            "native_batch": encode_request([AppendRaw(r) for r in records], Context.system()),
        }


@dataclass(frozen=True, slots=True)
class NativeRecordingPublication:
    """Submit the single saved batch once, after the spool worker's durable fence."""

    storage: StorageClient

    @staticmethod
    def _validated(
        job: RecordingJob, result: dict[str, object]
    ) -> tuple[tuple[WriteOp, ...], Context]:
        wire = result.get("native_batch")
        if not isinstance(wire, str):
            raise PublicationRejected("recording publication missing a prepared batch")
        try:
            ops, context = decode_request(wire)
        except InvalidRequest:
            raise PublicationRejected("recording publication has an invalid batch") from None
        if not ops or not isinstance(ops[0], AppendRaw) or context != Context.system():
            raise PublicationRejected("recording publication has an invalid batch")
        marker = ops[0].record
        if (
            not isinstance(marker, NewSequentialRecord)
            or marker.collection_channel_id != job.collection_channel_id
            or marker.preprocessor_id != RECORDING_PREPROCESSOR
            or marker.data_type != "audio_ref"
            or marker.id != result.get(PUBLISHED_AUDIO_REF_KEY)
            or format_utc(marker.event_start) != job.started_at
            or format_utc(marker.event_end) != result.get(DECODED_END_KEY)
            or marker.payload.get("file_ref")
            != FileRef(job.relative_path, job.sha256, job.size).to_json()
            or marker.payload.get("media_type") != job.media_type
            or marker.payload.get("upstream")
            != {
                "service": "ear-native",
                "capture_id": job.id,
                "record_id": job.id,
                "group_id": job.id,
            }
            or not all(
                isinstance(op, AppendRaw)
                and isinstance(op.record, NewSequentialRecord)
                and op.record.collection_channel_id == job.collection_channel_id
                and op.record.preprocessor_id == marker.preprocessor_id
                and op.record.preprocessor_version == marker.preprocessor_version
                and op.record.data_type in _DERIVED_AUDIO_TYPES
                and op.record.payload.get("audio_ref_id") == marker.id
                for op in ops[1:]
            )
        ):
            raise PublicationRejected("recording publication has an invalid batch")
        return ops, context

    @classmethod
    def validate_anchor(cls, job: RecordingJob, result: dict[str, object], version: str) -> None:
        """Check the saved task against its published marker before launching a processor."""
        ops, _ = cls._validated(job, result)
        marker = ops[0]
        if (
            len(ops) != 1
            or not isinstance(marker, AppendRaw)
            or not isinstance(marker.record, NewSequentialRecord)
            or "ear-native/" + marker.record.preprocessor_version != version
            or marker.record.id
            != deterministic_id(
                marker.record.event_start, "audio_ref", version, marker.record.dedup_key
            )
        ):
            raise PublicationRejected("inconsistent recording processor anchor")

    def confirm(self, job: RecordingJob, result: dict[str, object]) -> bool:
        """Read the scoped proof only; never use write as a receipt query."""
        if not isinstance(self.storage, RemoteStorageClient):
            return False
        ops, context = self._validated(job, result)
        return self.storage.verify_recording_receipt(job.id, fingerprint(ops, context), ops) is True

    def _stage_request(
        self, job: RecordingJob, result: dict[str, object], phase: RecordingPhase
    ) -> tuple[tuple[WriteOp, ...], Context, str]:
        ops, context = self._validated(job, result)
        marker = ops[0]
        assert isinstance(marker, AppendRaw)
        if not isinstance(marker.record, NewSequentialRecord):
            raise PublicationRejected("invalid recording stage")
        derived = ops[1:]
        if any(
            not isinstance(op, AppendRaw)
            or (op.record.data_type == "ambient_sound") != (phase == "ambient")
            for op in derived
        ):
            raise PublicationRejected("invalid recording stage")
        request_id = stage_request_id(marker.record.event_start, marker.record.id, phase)
        return derived, context, request_id

    def publish_stage(
        self, job: RecordingJob, result: dict[str, object], phase: RecordingPhase
    ) -> None:
        derived, context, request_id = self._stage_request(job, result, phase)
        if derived:
            self._publish(derived, context, request_id)

    def confirm_stage(
        self, job: RecordingJob, result: dict[str, object], phase: RecordingPhase
    ) -> bool:
        ops, context, request_id = self._stage_request(job, result, phase)
        return not ops or (
            isinstance(self.storage, RemoteStorageClient)
            and self.storage.verify_recording_receipt(request_id, fingerprint(ops, context), ops)
            is True
        )

    def __call__(self, job: RecordingJob, result: dict[str, object]) -> None:
        ops, context = self._validated(job, result)
        self._publish(ops, context, job.id)

    def _publish(self, ops: tuple[WriteOp, ...], context: Context, request_id: str) -> None:
        # Do not use ingest_native()/append_capture_batch() here. Those helpers may
        # retry a request in-process and return an ambiguous Pending. With no prior
        # attempt, a definite rejection is terminal; all unknowns must propagate.
        storage = self.storage

        def confirmed() -> bool:
            return (
                isinstance(storage, RemoteStorageClient)
                and storage.verify_recording_receipt(request_id, fingerprint(ops, context), ops)
                is True
            )

        try:
            if isinstance(storage, RemoteStorageClient):
                outcome = storage.write(ops, context, request_id=request_id)
            else:
                outcome = storage.write(ops, context)
        except (AuthenticationError, InvalidRequest, PermissionDenied, ResourceLimit):
            raise PublicationRejected("recording publication rejected") from None
        except CommitUnknown:
            if confirmed():
                return
            raise
        if not outcome.ok:
            raise PublicationRejected("recording publication rejected")
        unverifiable = len(outcome.results) != len(ops) or any(
            not isinstance(op, AppendRaw)
            or ack.index != i
            or ack.outcome not in ("written", "deduplicated")
            or ack.id != op.record.id
            or ack.data_type != op.record.data_type
            for i, (ack, op) in enumerate(zip(outcome.results, ops, strict=True))
        )
        if unverifiable and not confirmed():
            raise RuntimeError("recording publication could not verify receipt")
