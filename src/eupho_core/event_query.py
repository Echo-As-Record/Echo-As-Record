"""原始数据与记录的事件区间，以及时间与 ID 同向排序列表共用的游标。"""

import hmac
import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Callable
from datetime import datetime
from typing import Literal, LiteralString
from uuid import UUID

from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .common import Identifier, Timestamp
from .database import Database
from .http.errors import ApiError, ErrorDefinition
from .raw_data.models import DataType

_TIME = TypeAdapter(Timestamp)

INVALID_CURSOR = ErrorDefinition("invalid-cursor", "分页游标无效", 422)
INVALID_TIME_RANGE = ErrorDefinition("invalid-time-range", "查询起点必须早于终点", 422)


TimeMatch = Literal["overlaps", "starts_in", "ends_in", "contained_in"]


class EventFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[Identifier] = Field(
        default_factory=list[Identifier],
        max_length=100,
        description="对象 ID；可重复传参，取并集，至多 100 项",
    )
    type: list[DataType] = Field(
        default_factory=list, description="业务类型；重复传参取并集"
    )
    start: Timestamp | None = Field(
        default=None, description="事件时间查询起点（含），省略表示无下界"
    )
    end: Timestamp | None = Field(
        default=None, description="事件时间查询终点（不含），省略表示无上界"
    )
    time_match: TimeMatch = Field(
        default="overlaps", description="时间段匹配方式；瞬时事件始终按发生时刻匹配"
    )


class EventQuery(EventFilter):
    limit: int = Field(default=20, ge=1, le=100, description="每页最多返回的条数")
    cursor: str | None = Field(
        default=None, description="上一页返回的游标；首次查询省略"
    )
    order: Literal["asc", "desc"] = Field(
        default="desc", description="排序方向，时间相同按 ID 同向排序"
    )


Collection = Literal["raw-data", "records"]


def _event_scope(user_id: int, collection: Collection, query: EventQuery) -> bytes:
    # 保留原件与记录的既有签名输入。翻页可调整页长，类型并集与传参顺序无关。
    filters = query.model_dump(mode="json", exclude={"limit", "cursor"})
    filters["type"] = sorted(set(query.type))
    for key in ("exclude_type", "ids"):
        if values := filters.pop(key, None):
            filters[key] = sorted(set(values))
    # 旧记录查询只接受标量 format 或 null，保持原游标有效。
    if "format" in filters:
        formats = sorted(set(filters["format"]))
        filters["format"] = (
            formats if len(formats) > 1 else (formats[0] if formats else None)
        )
    return json.dumps([collection, user_id, filters], sort_keys=True).encode()


def encode_position(key: bytes, scope: bytes, position: bytes) -> str:
    signature = hmac.digest(key, scope + b"\0" + position, "sha256")
    return urlsafe_b64encode(position + signature).decode()


def encode_cursor(key: bytes, scope: bytes, at: datetime, row_id: UUID) -> str:
    """游标只携带排序位置和签名；调用方提供绑定资源、账号与查询条件的作用域。"""
    position = f"{_TIME.validate_python(at).isoformat()},{row_id}".encode()
    return encode_position(key, scope, position)


def decode_position(key: bytes, scope: bytes, cursor: str) -> bytes:
    if len(cursor) > 384 or not cursor.isascii():
        raise ApiError(INVALID_CURSOR)
    try:
        position = urlsafe_b64decode(cursor)[:-32]
        # 比较完整编码，同时拒绝宽松 Base64 解码接受的别名、额外字符等。
        if not hmac.compare_digest(cursor, encode_position(key, scope, position)):
            raise ApiError(INVALID_CURSOR)
        return position
    except ValueError:
        raise ApiError(INVALID_CURSOR) from None


def decode_cursor(key: bytes, scope: bytes, cursor: str) -> tuple[datetime, UUID]:
    if len(cursor) > 256:
        raise ApiError(INVALID_CURSOR)
    position = decode_position(key, scope, cursor)
    try:
        timestamp, row_id = position.decode().split(",")
        return datetime.fromisoformat(timestamp), UUID(row_id)
    except ValueError:
        raise ApiError(INVALID_CURSOR) from None


# 每项分别对应查询下界和上界。时间段保证 ended_at > started_at；
# 瞬时事件的 ended_at 为 NULL，四种模式都按 start <= started_at < end 匹配。
_BOUNDS: dict[str, tuple[LiteralString, LiteralString]] = {
    "starts_in": ("started_at >= %(start)s", "started_at < %(end)s"),
    "ends_in": (
        "COALESCE(ended_at, started_at) >= %(start)s",
        "COALESCE(ended_at, started_at) < %(end)s",
    ),
    "overlaps": (
        "(started_at >= %(start)s OR ended_at > %(start)s)",
        "started_at < %(end)s",
    ),
    "contained_in": (
        "started_at >= %(start)s",
        "started_at < %(end)s AND (ended_at IS NULL OR ended_at <= %(end)s)",
    ),
}


def event_conditions(
    query: EventFilter, conditions: list[LiteralString]
) -> list[LiteralString]:
    if query.start is not None and query.end is not None and query.start >= query.end:
        raise ApiError(INVALID_TIME_RANGE)

    where: list[LiteralString] = ["user_id = %(user_id)s"]
    if query.ids:
        where.append("id = ANY(%(ids)s)")
    if query.type:
        where.append("type = ANY(%(type)s)")
    where.extend(conditions)
    lower, upper = _BOUNDS[query.time_match]
    if query.start is not None:
        where.append(lower)
    if query.end is not None:
        where.append(upper)
    return where


def event_page[Item](
    db: Database,
    user_id: int,
    query: EventQuery,
    *,
    collection: Collection,
    column: Literal["started_at", "uploaded_at", "updated_at", "created_at"],
    conditions: list[LiteralString],
    parse: Callable[[DictRow], Item],
    fits: Callable[[Item, str | None], bool] | None = None,
) -> tuple[list[Item], str | None]:
    # 只有调用方提供的固定 SQL 片段参与拼接，所有参数值和账号均绑定执行。
    table = "raw_data" if collection == "raw-data" else "records"
    where = event_conditions(query, conditions)
    params = query.model_dump(exclude={"cursor"})
    params.update(user_id=user_id, take=query.limit + 1)
    direction, op = ("ASC", ">") if query.order == "asc" else ("DESC", "<")
    scope = _event_scope(user_id, collection, query)
    if query.cursor is not None:
        params["at"], params["id"] = decode_cursor(db.cursor_key, scope, query.cursor)
        where.append(f"({column}, id) {op} (%(at)s, %(id)s)")
    statement = (
        f"SELECT * FROM {table} WHERE {' AND '.join(where)} "
        f"ORDER BY {column} {direction}, id {direction} LIMIT %(take)s"
    )
    items: list[Item] = []
    cursor = None
    with db.connect() as conn:
        # 普通 SELECT 的 rowcount 包含多取的一条。按需解码，避免为短页展开全部 JSON。
        rows = conn.execute(statement, params)
        for index, row in enumerate(rows, start=1):
            item = parse(row)
            after = None
            if index < rows.rowcount and (fits is not None or index == query.limit):
                after = encode_cursor(db.cursor_key, scope, row[column], row["id"])
            if fits is not None and not fits(item, after):
                break
            items.append(item)
            cursor = after
            if index == query.limit:
                break
    return items, cursor
