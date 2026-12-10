"""Recording-owned conversion from private prepared rows to public sequential observations."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ear_contracts.sequential import NewSequentialRecord

RECORDING_PREPROCESSOR = "recording"


@dataclass(frozen=True, slots=True)
class PreparedObservation:
    """Private row before labels and cross-references for the batch have been resolved."""

    id: str
    data_type: str
    event_start: datetime
    event_end: datetime
    profile: str
    dedup_key: str
    payload: dict[str, Any]


def require_channel(value: str | None) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or not value.isprintable()
        or value == "recording_intake"
    ):
        raise ValueError("expected a trusted collection channel ID")
    return value


def channel_token(channel_id: str | None) -> str:
    """Use a bounded ASCII label internally; never substitute it for the public channel ID."""
    return hashlib.sha256(require_channel(channel_id).encode()).hexdigest()


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing recording display field")
    return value


def _display(row: PreparedObservation, labels: Mapping[str, str]) -> str:
    payload = row.payload
    match row.data_type:
        case "audio_ref":
            seconds = (row.event_end - row.event_start).total_seconds()
            return f"录音：{seconds:g} 秒。"
        case "local_speaker":
            return f"录音中的局部说话人：{labels[row.id]}。"
        case "transcript_segment":
            text = _text(payload.get("text"))
            speaker = payload.get("local_speaker_id")
            return text if speaker is None else f"【说话人 {labels[speaker]}】{text}"
        case "voiceprint":
            return f"说话人 {labels[payload['local_speaker_id']]} 的声纹记录。"
        case "ambient_sound":
            return f"检测到环境声：{_text(payload.get('label'))}。"
        case _:
            raise ValueError("unexpected recording result type")


def recording_rows(
    rows: Sequence[PreparedObservation],
    collection_channel_id: str | None,
) -> list[NewSequentialRecord]:
    channel_id = require_channel(collection_channel_id)
    labels = {
        row.id: _text(row.payload.get("label")) for row in rows if row.data_type == "local_speaker"
    }
    records = []
    for row in rows:
        name, separator, version = row.profile.partition("/")
        if name != "ear-native" or not separator or not version:
            raise ValueError("invalid recording preprocessor profile")
        records.append(
            NewSequentialRecord(
                id=row.id,
                data_type=row.data_type,
                event_start=row.event_start,
                event_end=row.event_end,
                collection_channel_id=channel_id,
                preprocessor_id=RECORDING_PREPROCESSOR,
                preprocessor_version=version,
                dedup_key=row.dedup_key,
                payload={**row.payload, "source_system": "ear-native"},
                display_text=_display(row, labels),
            )
        )
    return records
