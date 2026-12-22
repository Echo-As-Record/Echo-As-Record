"""Portable UUIDv7 for synthetic object/request IDs (Python 3.11+)."""

import secrets
import time
from uuid import UUID


def new_id():
    millis = time.time_ns() // 1_000_000
    bits = (millis << 80) | (7 << 76) | (secrets.randbits(12) << 64)
    return str(UUID(int=bits | (2 << 62) | secrets.randbits(62)))
