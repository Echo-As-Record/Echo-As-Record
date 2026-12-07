"""Compatibility list for the former single relation, with two opaque cursors."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import replace
from typing import Literal

from ear_contracts import SemanticRecord
from ear_extraction.attribution_reads import DOMAINS
from ear_storage_client import Page, ProtocolError, Query, Reader

from ear_api.config import Binding
from ear_api.upstream import GatewayError

# False = exhausted; None = beginning; str = opaque storage continuation.
Position = str | None | Literal[False]
MAX_CURSOR = 2048


def _scope(binding: Binding, query: Query) -> bytes:
    data = [
        "ear:attribution-list:v1",
        binding.subject,
        query.limit,
        query.include_superseded,
        [query.time.start.isoformat(), query.time.end.isoformat()] if query.time else None,
    ]
    return hmac.digest(
        binding.storage_token.get_secret_value().encode(), json.dumps(data).encode(), "sha256"
    )


def _cursor(scope: bytes, positions: list[Position]) -> str:
    body = (
        base64.urlsafe_b64encode(json.dumps(positions, separators=(",", ":")).encode())
        .decode()
        .rstrip("=")
    )
    token = body + "." + hmac.new(scope, body.encode(), hashlib.sha256).hexdigest()
    if len(token) > MAX_CURSOR:
        raise ProtocolError("invalid_relation_cursor")
    return token


def _positions(scope: bytes, token: str | None) -> list[Position]:
    if token is None:
        return [None, None]
    try:
        body, sig = token.split(".")
        if len(token) > MAX_CURSOR or not hmac.compare_digest(
            hmac.new(scope, body.encode(), hashlib.sha256).hexdigest(), sig
        ):
            raise ValueError
        values = json.loads(
            base64.b64decode(body + "=" * (-len(body) % 4), altchars=b"-_", validate=True)
        )
        if (
            not isinstance(values, list)
            or len(values) != 2
            or not all(v is None or v is False or (isinstance(v, str) and v) for v in values)
        ):
            raise ValueError
        return values
    except (UnicodeError, TypeError, ValueError):
        raise GatewayError(422, "invalid_cursor") from None


def split_page(reader: Reader, query: Query, binding: Binding) -> Page:
    """Merge (time NULLS LAST, ID) in the same authorized snapshot per page."""
    scope = _scope(binding, query)
    positions = _positions(scope, query.cursor)
    streams = list(DOMAINS.values())
    registry = reader.registry
    pages = []
    candidates: list[tuple[int, SemanticRecord]] = []
    for i, (owner, dtype) in enumerate(streams):
        pos = positions[i]
        spec = registry.data_types.get(dtype)
        if spec is None:
            raise GatewayError(403, "forbidden")
        if dtype not in registry.core_types or spec.writer != owner or spec.kind != "semantic":
            raise ProtocolError("attribution_profile_invalid")
        page = (
            Page((), None)
            if pos is False
            else reader.query(replace(query, data_type=dtype, cursor=pos))
        )
        pages.append(page)
        for row in page.items:
            if not isinstance(row, SemanticRecord) or row.data_type != dtype or row.writer != owner:
                raise ProtocolError("invalid_attribution")
            candidates.append((i, row))
    selected = sorted(
        candidates, key=lambda pair: (pair[1].event_start is None, pair[1].event_start, pair[1].id)
    )[: query.limit]
    for i, (_, dtype) in enumerate(streams):
        n = sum(index == i for index, _ in selected)
        page = pages[i]
        if n == len(page.items):
            positions[i] = page.next_cursor if page.next_cursor is not None else False
        elif n:
            # Ask storage for the exact resume point, never parse offset cursors.
            pos = positions[i]
            assert pos is not False
            partial = reader.query(replace(query, data_type=dtype, cursor=pos, limit=n))
            if partial.next_cursor is None or [r.id for r in partial.items] != [
                r.id for r in page.items[:n]
            ]:
                raise ProtocolError("inconsistent_attribution_page")
            positions[i] = partial.next_cursor
    token = None if all(p is False for p in positions) else _cursor(scope, positions)
    return Page(tuple(row for _, row in selected), token)
