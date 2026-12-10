"""Private profile for a provisioned, recording-only notes worker."""

import re
from collections.abc import Sequence
from datetime import timedelta

from ear_contracts import is_id
from ear_contracts.base import Id
from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION, NATIVE_PROFILE
from ear_contracts.sequential import SequentialRecord
from pydantic import field_validator

from ear_extraction.domain import Blocked, Interval, Model
from ear_extraction.source_evidence import EvidenceRecord

MAX_MANAGED_NOTES_WINDOW = timedelta(minutes=15)


class ManagedRecordingNotes(Model):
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

    approved_interval: Interval | None = None

    def scoped_evidence(
        self, raw: Sequence[EvidenceRecord], interval: Interval
    ) -> list[EvidenceRecord]:
        # Check again at evidence selection, even if the run was reread after the outer CAS.
        if self.approved_interval != interval:
            raise Blocked("portable_notes_interval_not_approved")
        return super().scoped_evidence(raw, interval)

    def accepts_version(self, row: SequentialRecord) -> bool:
        base = self.adapter_version.split("/", 1)[1]
        match = re.fullmatch(
            re.escape(base) + r"\.g([1-9][0-9]{0,9})\.a([1-9][0-9]{0,9})\.(?:cpu|cuda)-cpu-cpu",
            row.preprocessor_version,
        )
        return bool(
            match
            and row.payload.get("source_system") == "ear-native"
            and NATIVE_PROFILE.fullmatch(row.preprocessor_version.partition("+")[2])
            and max(int(match[1]), int(match[2])) <= 2**31 - 1
        )
