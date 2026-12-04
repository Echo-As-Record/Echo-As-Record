"""Private profile for a provisioned, recording-only notes worker."""

from datetime import timedelta

from ear_contracts import RawRecord, Source, is_id
from ear_contracts.base import Id
from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION, NATIVE_PROFILE
from pydantic import field_validator

from ear_extraction.domain import Blocked, Interval, Model

MAX_MANAGED_NOTES_WINDOW = timedelta(minutes=15)
_RECORDING_INTAKE = Source(device="recording_intake", channel="recording_intake", user="default")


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

    def scoped_evidence(self, raw: list[RawRecord], interval: Interval) -> list[RawRecord]:
        # Storage time queries return overlaps. Never send a whole utterance
        # that includes words outside the approved range; text cannot be clipped.
        contained = [
            row
            for row in raw
            if interval.start <= row.event_start and row.event_end <= interval.end
        ]
        for row in contained:
            text = row.payload.get("text")
            # These are the account-local scoped publisher's Storage-validated
            # rows. The API user cannot write transcript_segment, and C32 does
            # not issue another adapter identity. No audio or speaker read.
            if (
                row.source != _RECORDING_INTAKE
                or row.adapter_version != self.adapter_version
                or row.event_end <= row.event_start
                or not is_id(row.payload.get("audio_ref_id"))
                or not isinstance(text, str)
                or not text.strip()
            ):
                raise Blocked("managed_notes_recording_evidence_unverified")
        if not contained:
            raise Blocked("transcript_evidence_unavailable")
        return contained
