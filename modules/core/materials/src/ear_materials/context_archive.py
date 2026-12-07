"""Bounded framing checks for raw recorder Context, not GPS extraction."""

import gzip
import json
import zlib
from typing import BinaryIO

from ear_materials.policy import MaterialRejected

MAX_CONTEXT_BYTES = 32 << 20
_MAX_DECOMPRESSED = 16 << 20
_MAX_LINE = 256 << 10


def _reject_constant(_value: str) -> None:
    raise ValueError("invalid JSON constant")


def validate_context(stream: BinaryIO) -> None:
    total = 0
    try:
        with gzip.GzipFile(fileobj=stream) as contents:
            while line := contents.readline(min(_MAX_LINE, _MAX_DECOMPRESSED - total) + 1):
                total += len(line)
                if (
                    total > _MAX_DECOMPRESSED
                    or len(line) > _MAX_LINE
                    or not line.endswith(b"\n")
                    or not isinstance(
                        json.loads(line.decode("utf-8"), parse_constant=_reject_constant), dict
                    )
                ):
                    raise ValueError
    except (ValueError, EOFError, gzip.BadGzipFile, zlib.error, RecursionError):
        raise MaterialRejected("invalid recording context") from None
    if total == 0:
        raise MaterialRejected("empty recording context")
