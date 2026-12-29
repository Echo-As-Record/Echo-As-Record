"""按账号分页读取批次，不依赖当前绑定、用户授权或输出记录。"""

import json
from collections.abc import Callable
from typing import Literal, LiteralString

from pydantic import BaseModel, ConfigDict, Field

from ..common import Identifier, Timestamp
from ..database import Database
from ..event_query import decode_cursor, encode_cursor
from ..http.errors import NOT_FOUND, ApiError
from ..modules.models import ModuleName
from .coverage import PartialSummary
from .outcomes import PartialTask, RejectedTask, project_standard
from .tasks import Task

TaskStatus = Literal[
    "queued", "running", "succeeded", "partial", "failed", "cancelled", "rejected"
]


class TaskQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_data_id: Identifier | None = Field(
        default=None, description="按本人原始数据 ID 精确匹配"
    )
    processor: ModuleName | None = Field(
        default=None, description="按完整处理器模块 ID 精确匹配"
    )
    processor_version: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^[^\x00]+$",
        description="按批次锁定的模块软件版本精确匹配",
    )
    status: list[TaskStatus] = Field(
        default_factory=list[TaskStatus], description="批次状态；重复传参取并集"
    )
    created_after: Timestamp | None = Field(
        default=None, description="首次排队时间严格晚于此时刻"
    )
    updated_after: Timestamp | None = Field(
        default=None, description="最近状态变更时间严格晚于此时刻"
    )
    sort_by: Literal["created_at", "updated_at"] = Field(
        default="created_at", description="按首次排队时间或最近状态变更时间排序"
    )
    order: Literal["asc", "desc"] = Field(
        default="desc", description="排序方向，同一时刻按批次 ID 同向排序"
    )
    limit: int = Field(default=20, ge=1, le=100, description="每页最多返回的批次数")
    cursor: str | None = Field(
        default=None, description="上一页返回的游标；首次查询省略"
    )


type TaskSummary = Task | RejectedTask | PartialTask[PartialSummary]


class TaskPage(BaseModel):
    items: list[TaskSummary] = Field(description="符合条件的本人处理批次")
    next_cursor: str | None = Field(description="下一页游标；没有更多批次时为 null")


def list_tasks(
    db: Database,
    user_id: int,
    query: TaskQuery,
    *,
    fits: Callable[[TaskSummary, str | None], bool] | None = None,
) -> TaskPage:
    filters = query.model_dump(mode="json", exclude={"limit", "cursor"})
    filters["status"] = sorted(set(query.status))
    scope = json.dumps(
        ["processing", str(db.instance_id), user_id, filters], sort_keys=True
    ).encode()
    params = query.model_dump(exclude={"cursor"})
    params.update(user_id=user_id, take=query.limit + 1)
    where: list[LiteralString] = ["user_id = %(user_id)s"]
    if query.raw_data_id is not None:
        where.append("raw_data_id = %(raw_data_id)s")
    if query.processor is not None:
        where.append("processor = %(processor)s")
    if query.processor_version is not None:
        where.append("processor_version = %(processor_version)s")
    if query.status:
        where.append("status = ANY(%(status)s)")
    if query.created_after is not None:
        where.append("created_at > %(created_after)s")
    if query.updated_after is not None:
        where.append("updated_at > %(updated_after)s")

    column = query.sort_by
    direction, op = ("ASC", ">") if query.order == "asc" else ("DESC", "<")
    with db.connect() as conn:
        # 仅显式按原件筛选时要求原件存在；全量历史不能因原件缺失而消失。
        if (
            query.raw_data_id is not None
            and not conn.execute(
                "SELECT 1 FROM raw_data WHERE user_id=%s AND id=%s",
                (user_id, query.raw_data_id),
            ).fetchone()
        ):
            raise ApiError(NOT_FOUND)
        if query.cursor is not None:
            params["at"], params["id"] = decode_cursor(
                db.cursor_key, scope, query.cursor
            )
            where.append(f"({column}, id) {op} (%(at)s, %(id)s)")
        rows = conn.execute(
            "SELECT id, raw_data_id, processor, processor_version, status, attempts, "
            "result_count, failure, rejection_reason, rejection_message, created_at, updated_at, "
            "coverage - 'gaps' AS partial "
            f"FROM processing_tasks WHERE {' AND '.join(where)} "
            f"ORDER BY {column} {direction}, id {direction} LIMIT %(take)s",
            params,
        ).fetchall()
    items: list[TaskSummary] = []
    cursor = None
    for index, row in enumerate(rows[: query.limit], start=1):
        item = (
            PartialTask[PartialSummary].model_validate(row)
            if row["status"] == "partial"
            else project_standard(row)
        )
        after = None
        if index < len(rows) and (fits is not None or index == query.limit):
            after = encode_cursor(db.cursor_key, scope, row[column], row["id"])
        if fits is not None and not fits(item, after):
            break
        items.append(item)
        cursor = after
    return TaskPage(items=items, next_cursor=cursor)
