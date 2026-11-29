"""Native audio identity shared by the producer and Storage admission."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from ear_contracts.base import format_utc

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


def deterministic_id(
    event_start: datetime, data_type: str, adapter_version: str, dedup_key: str
) -> str:
    ms = int(event_start.timestamp() * 1000) & ((1 << 48) - 1)
    digest = hashlib.sha256(f"{data_type}\x1f{adapter_version}\x1f{dedup_key}".encode()).digest()
    rand_a = int.from_bytes(digest[:2]) & 0xFFF
    rand_b = int.from_bytes(digest[2:10]) & ((1 << 62) - 1)
    value = ms << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    h = f"{value:032x}"
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"
