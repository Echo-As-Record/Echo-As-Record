"""Shared wire primitives for account-directory helpers and the API."""

import json
from typing import Any

MAX_REVISION = 2147483647


class GatewayError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status, self.code = status, code
        super().__init__(code)


def decode_json_object(raw: str | bytes | bytearray, *, max_bytes: int = 65536) -> dict[str, Any]:
    """Decode a size-bounded JSON object with unique keys and no nonstandard constants."""

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def bad_constant(_value):
        raise ValueError("nonfinite number")

    try:
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if len(raw) > max_bytes:
            raise ValueError("JSON size limit")
        data = json.loads(raw, object_pairs_hook=pairs, parse_constant=bad_constant)
        if not isinstance(data, dict):
            raise ValueError("object required")
        return data
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        raise ValueError("invalid JSON object") from None
