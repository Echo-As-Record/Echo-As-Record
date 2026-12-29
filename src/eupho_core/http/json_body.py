"""以相同规则校验 JSON 请求和表单中的 JSON 元数据，不依赖具体业务路由。"""

import json

from fastapi import Request

from ..gateway.transfer import MAX_METADATA
from ..modules.models import Object
from .errors import CONTENT_TOO_LARGE, INVALID_JSON, UNSUPPORTED_MEDIA_TYPE, ApiError


def parse_json(raw: bytes, *, limit: int = MAX_METADATA) -> object:
    def unique(pairs: list[tuple[str, object]]) -> Object:
        value = dict(pairs)
        if len(pairs) != len(value):
            raise ValueError("duplicate key")
        return value

    if len(raw) > limit:
        raise ApiError(CONTENT_TOO_LARGE)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except ValueError, RecursionError:
        raise ApiError(INVALID_JSON) from None


async def strict_body(request: Request, *, limit: int = MAX_METADATA) -> None:
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        raise ApiError(UNSUPPORTED_MEDIA_TYPE)
    parse_json(await request.body(), limit=limit)
