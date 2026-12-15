"""Private profile for a provisioned, recording-only notes worker."""

from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import ClassVar

from ear_contracts import is_id
from ear_contracts.base import Id
from ear_contracts.native_audio import (
    NATIVE_ADAPTER_VERSION,
    NATIVE_PROFILE,
    NPU_MODEL_VERSION,
    NPU_PLACEMENT,
    parse_task_placement,
)
from ear_contracts.sequential import SequentialRecord
from pydantic import Field, field_validator

from ear_extraction.domain import Blocked, Interval, Model
from ear_extraction.source_evidence import EvidenceRecord

MAX_MANAGED_NOTES_WINDOW = timedelta(minutes=15)
MAX_PORTABLE_NOTES_WINDOW = timedelta(hours=24)


class ManagedRecordingNotes(Model):
    max_window: ClassVar[timedelta] = MAX_MANAGED_NOTES_WINDOW

    rule_id: Id
    adapter_version: str

    @field_validator("adapter_version")
    @classmethod
    def native_recording_version(cls, value: str) -> str:
        version, _, profile = value.partition("+")
        if version != NATIVE_ADAPTER_VERSION or not NATIVE_PROFILE.fullmatch(profile):
            raise ValueError("managed_notes_requires_pinned_recording_adapter_version")
        return value

    def accepts_version(self, row: SequentialRecord) -> bool:
        return row.preprocessor_version == self.adapter_version.split("/", 1)[1]

    def scoped_evidence(
        self, raw: Sequence[EvidenceRecord], interval: Interval
    ) -> list[EvidenceRecord]:
        # Storage time queries return overlaps. Never send a whole utterance
        # that includes words outside the approved range; text cannot be clipped.
        contained = [
            row
            for row in raw
            if interval.start <= row.event_start and row.event_end <= interval.end
        ]
        channels_by_audio: dict[str, str] = {}
        for row in contained:
            text = row.payload.get("text")
            # These are the account-local scoped publisher's Storage-validated
            # rows. The API user cannot write transcript_segment, and C32 does
            # not issue another adapter identity. No audio or speaker read.
            if (
                not isinstance(row, SequentialRecord)
                or row.data_type != "transcript_segment"
                or row.preprocessor_id != "recording"
                or not self.accepts_version(row)
                or row.event_end <= row.event_start
                or not is_id(row.payload.get("audio_ref_id"))
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise Blocked("managed_notes_recording_evidence_unverified")
            audio_id = row.payload["audio_ref_id"]
            if (
                channels_by_audio.setdefault(audio_id, row.collection_channel_id)
                != row.collection_channel_id
            ):
                raise Blocked("managed_notes_recording_evidence_unverified")
        if not contained:
            raise Blocked("transcript_evidence_unavailable")
        return contained


class PortableRecordingNotes(ManagedRecordingNotes):
    """Match exactly the historical Storage task-placement grammar, not current device settings."""

    max_window: ClassVar[timedelta] = MAX_PORTABLE_NOTES_WINDOW
    max_rows: ClassVar[int] = 12_000
    # An admission cap, not permission to truncate rows or drop dependencies.
    max_boundary_edges: ClassVar[int] = 20_000
    # Keep enough room for the provider's JSON-message envelope/second escaping layer.
    max_request_bytes: ClassVar[int] = 120 * 1024
    approved_interval: Interval | None = None
    # Only an operator-pinned predecessor, never discovered from stored evidence.
    previous_recording_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    def blocks(
        self, raw: list[EvidenceRecord], interval: Interval
    ) -> Iterator[tuple[Interval, list[EvidenceRecord]]]:
        """Split long windows at unobserved stretches, not at midnight or upload boundaries.

        Each independently segmented block needs only its own boundary evidence as
        dependencies. A dense *continuous* block can still be divided/merged by the
        ordinary bounded long-input segmenter. Never synthesize activity during gaps.
        """
        if interval.end - interval.start <= MAX_MANAGED_NOTES_WINDOW:
            yield interval, raw  # preserve short-window model input
            return
        start = 0
        covered_until = raw[0].event_end
        for index, row in enumerate(raw[1:], 1):
            if row.event_start - covered_until > timedelta(minutes=10):
                yield Interval(start=raw[start].event_start, end=covered_until), raw[start:index]
                start = index
            covered_until = max(covered_until, row.event_end)
        yield Interval(start=raw[start].event_start, end=covered_until), raw[start:]

    def scoped_evidence(
        self, raw: Sequence[EvidenceRecord], interval: Interval
    ) -> list[EvidenceRecord]:
        # Check again at evidence selection, even if the run was reread after the outer CAS.
        if self.approved_interval != interval:
            raise Blocked("portable_notes_interval_not_approved")
        return super().scoped_evidence(raw, interval)

    def accepts_version(self, row: SequentialRecord) -> bool:
        task = parse_task_placement("ear-native/" + row.preprocessor_version)
        return bool(
            task
            and (
                task[0] == self.adapter_version
                or (
                    self.previous_recording_sha256 is not None
                    and task[0]
                    == f"{NATIVE_ADAPTER_VERSION}+local-{self.previous_recording_sha256}"
                )
            )
            and row.payload.get("source_system") == "ear-native"
            and (row.payload.get("model_version") == NPU_MODEL_VERSION)
            == (task[1] == NPU_PLACEMENT)
        )
