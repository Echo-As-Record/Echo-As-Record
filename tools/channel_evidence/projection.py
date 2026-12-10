"""Project explicitly selected normalized records into the generic intake contract."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any, Literal

from ear_contracts.sequential import NewSequentialRecord, SequentialRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE, EvidenceSubmission

Channel = Literal["uploaded_recording"]
Record = SequentialRecord | NewSequentialRecord
Project = Callable[[Record], EvidenceSubmission | None]


class ChannelError(RuntimeError):
    """A fixed, safe-to-report diagnostic; never contains source input or credentials."""


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ChannelError("missing or invalid textual field")
    return value


def _revision(payload: dict[str, Any], *, default: int | None = None) -> int:
    value = payload.get("revision", default)
    if type(value) is not int or value < 1:
        raise ChannelError("invalid source revision")
    return value


def _submission(
    row: Record,
    channel: Channel,
    key: tuple[str, ...],
    revision: int,
    kind: Literal["text", "context"],
    text: str,
) -> EvidenceSubmission | None:
    if not text.strip():
        return None
    # Stable, exact provenance, not derived from text similarity, filename or ingestion time.
    # Include channel even though the receiver also namespaces by trusted writer identity.
    identity = (
        SOURCE_EVIDENCE,
        channel,
        row.collection_channel_id,
        row.preprocessor_id,
        row.data_type,
        row.preprocessor_version,
        *key,
    )
    source_id = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return EvidenceSubmission(
        source_id=source_id,
        revision=revision,
        event_start=row.event_start,
        event_end=row.event_end,
        kind=kind,
        text=text,
    )


def _audio(row: Record, channel: Channel) -> EvidenceSubmission | None:
    if row.data_type == "transcript_segment":
        text = _text(row.payload, "text")
        kind = "text"
    elif row.data_type == "ambient_sound":
        label = _text(row.payload, "label")
        if not label.strip():
            return None
        text = "Detected ambient sound: " + label
        kind = "context"
    else:
        return None  # No file paths, voiceprints, GPS, or arbitrary sensor data on this wire.
    return _submission(
        row, channel, (row.dedup_key,), _revision(row.payload, default=1), kind, text
    )


def uploaded_recording(row: Record) -> EvidenceSubmission | None:
    """Consume normalized raw records from the existing native recognition path."""
    if row.preprocessor_id != "recording" or row.payload.get("source_system") != "ear-native":
        raise ChannelError("not a native recognition output")
    return _audio(row, "uploaded_recording")


PROJECTORS: dict[Channel, Project] = {
    "uploaded_recording": uploaded_recording,
}
