"""Read this account's existing receipt metadata, not producer tasks or audio."""

import re

from ear_api.app import params
from ear_api.boundary import response
from ear_api.upstream import GatewayError


def mount_queries(routes):
    routes.get("raw-materials", "query.receipts", receipts, legacy=True)


async def receipts(request, reader):
    cursor = params(request, {"before"}).get("before")
    if request.scope["ear_api.body"] or (
        cursor is not None and not re.fullmatch(r"[1-9][0-9]{0,15}", cursor)
    ):
        raise GatewayError(422, "invalid_input")
    before = int(cursor) if cursor is not None else None
    if before is not None and before >= 2**53:
        raise GatewayError(422, "invalid_input")
    try:
        return response(await reader(before))
    except Exception as exc:
        if getattr(exc, "code", None) == "forbidden":
            raise GatewayError(403, "forbidden") from None
        raise GatewayError(503, "device_exchange_unavailable") from None
