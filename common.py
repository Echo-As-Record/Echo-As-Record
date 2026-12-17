"""HTTP 与数据库共用的标识符和绝对时间。"""

import re
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from pydantic import UUID7, BeforeValidator, PlainSerializer


def _identifier(value: object) -> object:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value
    ):
        raise ValueError("需要小写、带连字符的 UUID")
    return value


def _timestamp(value: object) -> datetime:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    ):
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


Identifier = Annotated[UUID7, BeforeValidator(_identifier)]
Timestamp = Annotated[
    datetime,
    BeforeValidator(_timestamp),
    PlainSerializer(_utc_string, when_used="json"),
]
