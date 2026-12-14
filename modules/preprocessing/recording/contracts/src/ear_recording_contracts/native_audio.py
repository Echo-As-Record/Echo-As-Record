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

NPU_PLACEMENT = "npu-cpu-cpu"
NPU_MODEL_VERSION = "moss-e8681d68-bf16-v1-npu-cpu-cpu"
_TASK_SUFFIX = re.compile(r"\.g([1-9][0-9]{0,9})\.a([1-9][0-9]{0,9})\.((?:cpu|cuda|npu)-cpu-cpu)\Z")


def parse_task_placement(version: str) -> tuple[str, str] | None:
    """Return the exact base adapter version and placement of a published task."""
    prefix = NATIVE_ADAPTER_VERSION + "+"
    if not version.startswith(prefix) or not NATIVE_PROFILE.fullmatch(version[len(prefix) :]):
        return None
    match = _TASK_SUFFIX.search(version)
    if not match or max(int(match[1]), int(match[2])) > 2**31 - 1:
        return None
    base = version[: match.start()]
    # External shims cannot acquire an NPU identity by supplying a placement.
    if match[3] == NPU_PLACEMENT and not re.fullmatch("local-[0-9a-f]{64}", base[len(prefix) :]):
        return None
    return base, match[3]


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
