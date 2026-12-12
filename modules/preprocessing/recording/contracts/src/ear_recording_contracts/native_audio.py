"""Native audio identity shared by the producer and Storage admission."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Literal

from ear_contract_primitives.base import format_utc
from ear_contract_primitives.ids import deterministic_id

NATIVE_ADAPTER_VERSION = "ear-native/0.1.0"
NATIVE_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def native_input_key(
    channel: str,
    user: str,
    device: str,
    capture_id: str,
    record_id: str,
    group_id: str,
    started_at: datetime,
    ended_at: datetime,
    media_type: str,
    path: str,
    sha256: str,
    size: int,
) -> str:
    # Bind every provider-visible descriptor, but not the private absolute root.
    fields = (
        channel,
        user,
        device,
        capture_id,
        record_id,
        group_id,
        format_utc(started_at),
        format_utc(ended_at),
        media_type,
        path,
        sha256,
        size,
    )
    encoded = json.dumps(fields, ensure_ascii=True, separators=(",", ":")).encode()
    return "ear-native:input-v1:" + hashlib.sha256(encoded).hexdigest()


RecordingPhase = Literal["speech", "ambient"]


def stage_request_id(event_start: datetime, audio_id: str, phase: RecordingPhase) -> str:
    return deterministic_id(event_start, "recording_stage", "v1", f"{audio_id}:{phase}")
