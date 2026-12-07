"""Stable identifiers used across observation producers and storage."""

import hashlib
from datetime import datetime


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
