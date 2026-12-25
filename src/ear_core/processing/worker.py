"""核验候选、渲染记录并原子发布结果，不启动模块。"""

import json
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json
from pydantic import BaseModel, ConfigDict, model_validator

from ..common import Timestamp
from ..database import Database
from ..raw_data.models import DataType, FormatName
from ..records.formats import render_content
from ..records.models import Content, Data
from ..records.storage import read_format
from .registry import Processor
from .staging import MAX_CONTENT, Candidates, Rows
from .tasks import Task


@dataclass(frozen=True)
class ClaimedTask:
    user_id: int
    task: Task
    claim_id: UUID
    policy_revision: UUID


class Result(BaseModel):
    """只接受业务字段；用户、来源、批次、生产者和记录 ID 不能由结果指定。"""

    model_config = ConfigDict(extra="forbid")
    type: DataType
    started_at: Timestamp
    ended_at: Timestamp | None
    evidence: Literal["observed", "computed", "inferred"]
    content: Content | None = None
    format: FormatName | None = None
    data: Data | None = None

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.type == "base" or (
            self.ended_at is not None and self.started_at >= self.ended_at
        ):
            raise ValueError
        if self.format is None:
            if (
                self.data is not None
                or not self.content
                or not self.content.strip()
                or len(self.content.encode()) > 65536
            ):
                raise ValueError
        elif self.data is None or self.content is not None:
            raise ValueError
        return self


def validated_rows(
    conn: Connection[DictRow], processor: Processor, rows: Rows
) -> Iterator[tuple[Result, str]]:
    # 结构、声明和格式校验在接收和最终发布时走相同路径。只缓存本块用到的格式。
    formats: dict[str, tuple[Data, str]] = {}
    for row in rows:
        item = Result.model_validate(row)
        if not processor.spec.allows(item.type, item.format, item.evidence):
            raise ValueError("result outside declared output combinations")
        if item.format is not None and item.data is not None:
            if item.format not in formats:
                formats[item.format] = read_format(conn, item.format)
            definition, template = formats[item.format]
            yield item, render_content(definition, template, item.data)
        elif item.content is not None:
            yield item, item.content
        else:
            raise ValueError("missing content")


def _insert(
    conn: Connection[DictRow],
    claim: ClaimedTask,
    item: Result,
    content: str,
    timezone: str | None,
) -> None:
    conn.execute(
        """INSERT INTO records (user_id,id,raw_data_id,producer,producer_version,processing_id,
        started_at,ended_at,timezone,revision,type,evidence,content,format,data)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            claim.user_id,
            uuid7(),
            claim.task.raw_data_id,
            claim.task.processor,
            claim.task.processor_version,
            claim.task.id,
            item.started_at,
            item.ended_at,
            timezone,
            uuid7(),
            item.type,
            item.evidence,
            content,
            item.format,
            Json(item.data) if item.data is not None else None,
        ),
    )


def publish(
    db: Database,
    claim: ClaimedTask,
    rows: Rows | Candidates,
    authorize: Callable[[Connection[DictRow]], Processor | None],
    current: Callable[[], bool],
) -> bool:
    """调用方按通道锁定并核验本次尝试；在同一事务内校验全部候选并发布。"""
    batches: Iterable[Rows]
    if isinstance(rows, Candidates):
        batches = rows.batches(claim.claim_id)
        expected = rows.count
    else:
        if (
            len(rows) > 100
            or len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
            > 2 * 1024 * 1024
        ):
            raise ValueError
        batches = (rows,)
        expected = len(rows)
    with db.connect() as conn:
        processor = authorize(conn)
        if not processor:
            return False
        raw = conn.execute(
            "SELECT timezone FROM raw_data WHERE user_id=%s AND id=%s",
            (claim.user_id, claim.task.raw_data_id),
        ).fetchone()
        if raw is None:
            raise ValueError
        count = content_bytes = 0
        for batch in batches:
            if not current():
                conn.rollback()
                return False
            for item, text in validated_rows(conn, processor, batch):
                count += 1
                content_bytes += len(text.encode())
                if content_bytes > MAX_CONTENT:
                    raise ValueError("published content too large")
                _insert(conn, claim, item, text, raw["timezone"])
        if count != expected:
            raise ValueError("incomplete candidate batch")
        changed = conn.execute(
            """UPDATE processing_tasks SET status='succeeded', result_count=%s,
            claim_id=NULL, lease_until=NULL,updated_at=clock_timestamp() WHERE user_id=%s AND id=%s
            AND claim_id=%s AND lease_until>clock_timestamp()""",
            (count, claim.user_id, claim.task.id, claim.claim_id),
        )
        if changed.rowcount != 1 or (not current()):
            conn.rollback()
            return False
        return True
