import hmac
import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime
from typing import Literal, LiteralString
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from common import Identifier, Timestamp
from database import Database
from errors import ApiError, ErrorDefinition
from raw_models import DataType, RawData, RawPage

INVALID_CURSOR = ErrorDefinition("invalid-cursor", "分页游标无效", 422)
INVALID_TIME_RANGE = ErrorDefinition("invalid-time-range", "查询起点必须早于终点", 422)


class RawQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: list[DataType] = Field(
        default_factory=list, description="业务类型；重复传参取并集"
    )
    source_type: DataType | None = Field(default=None, description="来源类别")
    source_id: Identifier | None = Field(default=None, description="来源实例 ID")
    capture_device_id: Identifier | None = Field(
        default=None, description="采集客户端安装 ID"
    )
    start: Timestamp | None = Field(
        default=None, description="事件时间查询起点（含），省略表示无下界"
    )
    end: Timestamp | None = Field(
        default=None, description="事件时间查询终点（不含），省略表示无上界"
    )
    time_match: Literal["overlaps", "starts_in", "ends_in", "contained_in"] = Field(
        default="overlaps", description="时间段匹配方式；瞬时事件始终按发生时刻匹配"
    )
    limit: int = Field(default=20, ge=1, le=100, description="每页最多返回的条数")
    cursor: str | None = Field(
        default=None, description="上一页返回的游标；首次查询省略"
    )
    order: Literal["asc", "desc"] = Field(
        default="desc", description="排序方向，时间相同按 ID 同向排序"
    )
    sort_by: Literal["started_at", "uploaded_at"] = Field(
        default="started_at", description="按事件起点或上传时间排序，不改变事件时间筛选"
    )


def _sign(key: bytes, user_id: int, query: RawQuery, position: bytes) -> str:
    # 只把排序位置和签名放在游标中。翻页可以调整页长，类型并集与传参顺序无关。
    filters = query.model_dump(mode="json", exclude={"limit", "cursor"})
    filters["type"] = sorted(set(query.type))
    scope = json.dumps(["raw-data", user_id, filters], sort_keys=True).encode()
    signature = hmac.digest(key, scope + b"\0" + position, "sha256")
    return urlsafe_b64encode(position + signature).decode()


def _position(
    key: bytes, user_id: int, query: RawQuery, cursor: str
) -> tuple[datetime, UUID]:
    if len(cursor) > 256 or not cursor.isascii():
        raise ApiError(INVALID_CURSOR)
    try:
        position = urlsafe_b64decode(cursor)[:-32]
        # 比较完整编码，同时拒绝宽松 Base64 解码接受的别名、额外字符等。
        if not hmac.compare_digest(cursor, _sign(key, user_id, query, position)):
            raise ApiError(INVALID_CURSOR)
        timestamp, raw_id = position.decode().split(",")
        return datetime.fromisoformat(timestamp), UUID(raw_id)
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


def list_raw_data(db: Database, user_id: int, query: RawQuery) -> RawPage:
    if query.start is not None and query.end is not None and query.start >= query.end:
        raise ApiError(INVALID_TIME_RANGE)

    params = query.model_dump(exclude={"cursor"})
    params.update(user_id=user_id, take=query.limit + 1)
    where: list[LiteralString] = ["user_id = %(user_id)s"]
    if query.type:
        where.append("type = ANY(%(type)s)")
    if query.source_type is not None:
        where.append("source_type = %(source_type)s")
    if query.source_id is not None:
        where.append("source_id = %(source_id)s")
    if query.capture_device_id is not None:
        where.append("capture_device_id = %(capture_device_id)s")
    lower, upper = _BOUNDS[query.time_match]
    if query.start is not None:
        where.append(lower)
    if query.end is not None:
        where.append(upper)

    column = "started_at" if query.sort_by == "started_at" else "uploaded_at"
    direction, op = ("ASC", ">") if query.order == "asc" else ("DESC", "<")
    if query.cursor is not None:
        params["at"], params["id"] = _position(
            db.cursor_key, user_id, query, query.cursor
        )
        where.append(f"({column}, id) {op} (%(at)s, %(id)s)")
    statement = (
        f"SELECT * FROM raw_data WHERE {' AND '.join(where)} "
        f"ORDER BY {column} {direction}, id {direction} LIMIT %(take)s"
    )
    with db.connect() as conn:
        rows = conn.execute(statement, params).fetchall()

    items = [RawData.model_validate(row) for row in rows[: query.limit]]
    cursor = None
    if len(rows) > query.limit:
        last = items[-1]
        at = last.started_at if query.sort_by == "started_at" else last.uploaded_at
        cursor = _sign(
            db.cursor_key, user_id, query, f"{at.isoformat()},{last.id}".encode()
        )
    return RawPage(items=items, next_cursor=cursor)
