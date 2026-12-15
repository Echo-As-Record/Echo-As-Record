"""Version 1 HTTP helpers for trusted query providers, exposed as ``routes.http``.

Handlers pass the opaque request to ``params`` and use ``pagination`` to bound
queries. Return a ``response`` or raise ``error(status, code)``. No provider
needs to import the API application, its middleware or its upstream transport.
"""

import re

from fastapi import Request

from ear_api.boundary import response as response
from ear_api.upstream import GatewayError

error = GatewayError


def params(request: Request, allowed: set[str]) -> dict[str, str]:
    items = list(request.query_params.multi_items())
    result = dict(items)
    if len(result) != len(items) or not set(result) <= allowed:
        raise GatewayError(422, "invalid_input")
    return result


def integer(value: str, minimum: int = 1, maximum: int = 100) -> int:
    if not re.fullmatch(r"[0-9]{1,10}", value) or not minimum <= int(value) <= maximum:
        raise GatewayError(422, "invalid_input")
    return int(value)


def pagination(values: dict[str, str], *, max_cursor: int = 512) -> tuple[int, str | None]:
    cursor = values.get("cursor")
    if cursor is not None and (not cursor or len(cursor) > max_cursor):
        raise GatewayError(422, "invalid_input")
    return integer(values.get("limit", "50")), cursor
