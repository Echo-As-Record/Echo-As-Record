"""API 版本及 HTTP 与数据库共用的标识符和绝对时间。"""

import re
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from pydantic import UUID7, BeforeValidator, Field, PlainSerializer, WithJsonSchema

SERVER_VERSION = "0.11.0"
API_VERSION = "dev0-2"
API_PREFIX = f"/api/{API_VERSION}"

UserID = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]


def _identifier(value: object) -> object:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value
    ):
        raise ValueError("需要小写、带连字符的 UUID")
    return value


_RFC3339 = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])$"
)


def _timestamp(value: object) -> datetime:
    if isinstance(value, str) and re.fullmatch(_RFC3339, value):
        value = datetime.fromisoformat(value.replace("z", "Z"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("需要带时区的 RFC 3339 时间")
    try:
        return value.astimezone(UTC)
    except OverflowError as exc:
        raise ValueError("时间超出范围") from exc


def _utc_string(value: datetime) -> str:
    return (
        value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    )


Identifier = Annotated[
    UUID7,
    BeforeValidator(_identifier),
    WithJsonSchema(
        {
            "type": "string",
            "format": "uuid7",
            "pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        }
    ),
]
Timestamp = Annotated[
    datetime,
    BeforeValidator(_timestamp),
    PlainSerializer(_utc_string, when_used="json"),
    WithJsonSchema(
        {"type": "string", "format": "date-time", "pattern": _RFC3339},
        mode="validation",
    ),
    WithJsonSchema(
        {
            "type": "string",
            "format": "date-time",
            "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$",
            "examples": ["2026-12-17T10:00:00.000000Z"],
        },
        mode="serialization",
    ),
]
