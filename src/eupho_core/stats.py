"""本人列表的同条件统计；只允许资源自己的固定分组列，不接收表达式。"""

from typing import Any, Literal, LiteralString

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel, Field

GroupColumn = Literal[
    "processor",
    "status",
    "type",
    "format",
    "producer",
    "evidence",
    "source_type",
    "media_type",
]
MAX_GROUPS = 100


class GroupCount(BaseModel):
    key: str | None = Field(description="分组值；null 为该字段无值的条目")
    count: int = Field(ge=1, description="本组条数")


class Stats(BaseModel):
    total: int = Field(ge=0, description="所有匹配项总数，包含未列出的组")
    group_by: GroupColumn | None = Field(description="分组字段；null 表示仅统计总数")
    groups: list[GroupCount] = Field(
        max_length=MAX_GROUPS, description="按数量倒序、同值按键升序，空键最后"
    )
    truncated: bool = Field(description="超过 100 组时只列前 100 组")


def count_groups(
    conn: Connection[DictRow],
    table: Literal["records", "raw_data", "processing_tasks"],
    where: list[LiteralString],
    params: dict[str, Any],
    group_by: GroupColumn | None,
) -> Stats:
    selection = f"FROM {table} WHERE {' AND '.join(where)}"
    if group_by is None:
        (row,) = conn.execute(
            f"SELECT count(*) AS total {selection}", params
        ).fetchall()
        return Stats(total=row["total"], group_by=None, groups=[], truncated=False)
    # 合计与分组在同一个语句快照中计算，避免并发写入导致两次查询不一致。
    rows = conn.execute(
        f"SELECT {group_by} AS key, count(*) AS count, sum(count(*)) OVER () AS total "
        f'{selection} GROUP BY {group_by} ORDER BY count DESC, {group_by} COLLATE "C" ASC NULLS LAST LIMIT %(take)s',
        params | {"take": MAX_GROUPS + 1},
    ).fetchall()
    return Stats(
        total=int(rows[0]["total"]) if rows else 0,
        group_by=group_by,
        groups=[GroupCount.model_validate(row) for row in rows[:MAX_GROUPS]],
        truncated=len(rows) > MAX_GROUPS,
    )
