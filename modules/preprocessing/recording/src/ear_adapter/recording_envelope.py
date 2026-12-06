"""Recording-owned conversion from private prepared rows to public sequential observations."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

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
        case "gps_point":
            lat, lon = payload["latitude"], payload["longitude"]
            accuracy = payload.get("accuracy_m")
            suffix = "" if accuracy is None else f"，精度约 {accuracy:g} 米"
            return f"定位：纬度 {lat}°，经度 {lon}°{suffix}。"
        case "phone_info":
            if payload.get("kind") == "event":
                return f"手机状态变化：{_text(payload.get('event_type'))}。"
            if payload.get("kind") == "snapshot" and isinstance(payload.get("state"), dict):
                # Only render a small allowlist of scalar observations, not arbitrary raw metadata.
                state = payload["state"]
                fields: list[str] = []
                battery = state.get("battery_percent")
                if type(battery) in (int, float):
                    fields.append(f"电量 {battery}%")
                if isinstance(charging := state.get("is_charging"), bool):
                    fields.append("正在充电" if charging else "未充电")
                if isinstance(locked := state.get("is_locked"), bool):
                    fields.append("已锁屏" if locked else "未锁屏")
                if isinstance(app := state.get("foreground_app"), str) and app.strip():
                    fields.append(f"前台应用：{app}")
                return "手机状态：" + "，".join(fields) + "。" if fields else "手机状态快照。"
            raise ValueError("unexpected phone observation kind")
        case _:
            raise ValueError("unexpected recording result type")


def recording_rows(
    rows: Sequence[PreparedObservation],
    collection_channel_id: str | None,
    *,
    producer: Literal["ear-audio", "ear-native"],
) -> list[NewSequentialRecord]:
    channel_id = require_channel(collection_channel_id)
    source_system = "ear" if producer == "ear-audio" else "ear-native"
    labels = {
        row.id: _text(row.payload.get("label")) for row in rows if row.data_type == "local_speaker"
    }
    records = []
    for row in rows:
        name, separator, version = row.profile.partition("/")
        if name != producer or not separator or not version:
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
                payload={**row.payload, "source_system": source_system},
                display_text=_display(row, labels),
            )
        )
    return records
