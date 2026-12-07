"""Bounded, credential-free lifecycle projection frames for both mapped read paths."""

from __future__ import annotations

import hashlib
import json
import re

# A page size is a transport limit, not a deployment limit. Even worst-case
# 32-byte subjects fit the small API probe frame alongside the verified view.
PAGE_ROWS = 96
DIRECTORY_BYTES = 1 << 20
LISTINGS = {"snapshot", "pending_initializations", "slot_bindings"}
_CURSOR = re.compile(r"([1-9][0-9]{0,6})\.([a-f0-9]{64})")


def encoded(rows: list) -> bytes:
    return json.dumps(rows, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def valid_cursor(value: object) -> bool:
    return isinstance(value, str) and _CURSOR.fullmatch(value) is not None


def page(result: list | tuple | dict, cursor: str | None) -> list | tuple | dict:
    """Legacy single-frame shapes for small projections; consistency-fenced continuations."""
    if cursor is None and len(result) <= PAGE_ROWS:
        return result
    rows = list(result.items() if isinstance(result, dict) else result)
    digest = hashlib.sha256(encoded(rows)).hexdigest()
    offset = 0
    if cursor is not None:
        match = _CURSOR.fullmatch(cursor)
        if match is None:
            raise ValueError("invalid projection cursor")
        if digest != match[2]:
            # Distinct from a malformed/unsafe directory or broken transport:
            # a resident reader can discard the whole pass and try again later.
            return {"changed": True}
        offset = int(match[1])
        if offset % PAGE_ROWS or offset >= len(rows):
            raise ValueError("invalid projection offset")
    return {"rows": rows[offset : offset + PAGE_ROWS], "digest": digest, "total": len(rows)}
