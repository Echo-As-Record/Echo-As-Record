from typing import Literal, LiteralString

from pydantic import Field

from ..common import Identifier
from ..database import Database
from ..event_query import EventQuery, event_page
from .models import DataType, RawData, RawPage


class RawQuery(EventQuery):
    source_type: DataType | None = Field(default=None, description="来源类别")
    source_id: Identifier | None = Field(default=None, description="来源实例 ID")
    capture_device_id: Identifier | None = Field(
        default=None, description="采集客户端安装 ID"
    )
    sort_by: Literal["started_at", "uploaded_at"] = Field(
        default="started_at", description="按事件起点或上传时间排序，不改变事件时间筛选"
    )


def list_raw_data(db: Database, user_id: int, query: RawQuery) -> RawPage:
    where: list[LiteralString] = []
    if query.source_type is not None:
        where.append("source_type = %(source_type)s")
    if query.source_id is not None:
        where.append("source_id = %(source_id)s")
    if query.capture_device_id is not None:
        where.append("capture_device_id = %(capture_device_id)s")
    rows, cursor = event_page(
        db,
        user_id,
        query,
        collection="raw-data",
        column=query.sort_by,
        conditions=where,
    )
    return RawPage(
        items=[RawData.model_validate(row) for row in rows], next_cursor=cursor
    )
