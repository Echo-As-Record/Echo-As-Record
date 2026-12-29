from collections.abc import Callable
from typing import Literal, LiteralString

from pydantic import Field

from ..common import Identifier
from ..database import Database
from ..event_query import EventFilter, EventQuery, event_conditions, event_page
from ..stats import Stats, count_groups
from .models import DataType, RawData, RawPage


class RawFilter(EventFilter):
    source_type: DataType | None = Field(default=None, description="来源类别")
    source_id: Identifier | None = Field(default=None, description="来源实例 ID")
    capture_device_id: Identifier | None = Field(
        default=None, description="采集客户端安装 ID"
    )


class RawStatsQuery(RawFilter):
    group_by: Literal["type", "format", "source_type", "media_type"] | None = Field(
        default=None, description="按指定字段分组计数；省略只计总数"
    )


class RawQuery(RawFilter, EventQuery):
    sort_by: Literal["started_at", "uploaded_at"] = Field(
        default="started_at", description="按事件起点或上传时间排序，不改变事件时间筛选"
    )


def _conditions(query: RawFilter) -> list[LiteralString]:
    where: list[LiteralString] = []
    if query.source_type is not None:
        where.append("source_type = %(source_type)s")
    if query.source_id is not None:
        where.append("source_id = %(source_id)s")
    if query.capture_device_id is not None:
        where.append("capture_device_id = %(capture_device_id)s")
    return where


def raw_stats(db: Database, user_id: int, query: RawStatsQuery) -> Stats:
    where = event_conditions(query, _conditions(query))
    with db.connect() as conn:
        return count_groups(
            conn,
            "raw_data",
            where,
            query.model_dump() | {"user_id": user_id},
            query.group_by,
        )


def list_raw_data(
    db: Database,
    user_id: int,
    query: RawQuery,
    *,
    fits: Callable[[RawData, str | None], bool] | None = None,
) -> RawPage:
    items, cursor = event_page(
        db,
        user_id,
        query,
        collection="raw-data",
        column=query.sort_by,
        conditions=_conditions(query),
        parse=RawData.model_validate,
        fits=fits,
    )
    return RawPage(items=items, next_cursor=cursor)
