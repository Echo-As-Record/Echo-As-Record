"""一次领取一件任务。解析在事务外完成；这里不启动进程、不向模块交付用户令牌。"""

import json
import time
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
from ..raw_data.models import DataType, FormatName, RawData
from ..records.formats import render_content
from ..records.models import Content, Data
from ..records.storage import read_format
from .registry import (
    LEGACY,
    RETIRED,
    Processor,
    Registration,
    registered,
    task_delivery,
)
from .staging import MAX_CONTENT, Candidates, Rows
from .tasks import Task, permitted, read_policy


@dataclass(frozen=True)
class ClaimedTask:
    user_id: int
    task: Task
    claim_id: UUID
    policy_revision: UUID


@dataclass(frozen=True)
class Claim(ClaimedTask):
    delivery: tuple[UUID, UUID]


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


def recover_expired(db: Database) -> int:
    """只清理当前支持的处理器的过期租约，不领取、不重新排队。"""
    with db.connect() as conn:
        return conn.execute(
            """UPDATE processing_tasks SET status='failed', failure='interrupted',
            claim_id=NULL, lease_until=NULL, updated_at=clock_timestamp()
            WHERE status='running' AND lease_until <= clock_timestamp()
            AND processor IN (SELECT id FROM module_installations WHERE definition->>'role'='processor'
                AND (id=ANY(%s) OR (id <> ALL(%s) AND json_typeof(definition->'processor')='object')))""",
            (list(LEGACY), list(RETIRED)),
        ).rowcount


def claim_next(
    db: Database, processor: str, *, expected: Registration | None = None
) -> Claim | None:
    with db.connect() as conn:
        entry = registered(conn, processor)
        if entry is None or (expected is not None and entry != expected):
            return None
        row = conn.execute(
            """UPDATE processing_tasks t SET status='running', claim_id=%s,
            lease_until=clock_timestamp()+interval '60 seconds',updated_at=clock_timestamp(),attempts=attempts+1
            FROM (SELECT user_id,id FROM processing_tasks WHERE status='queued' AND processor=%s AND processor_version=%s
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED) q
            WHERE t.user_id=q.user_id AND t.id=q.id RETURNING t.*""",
            (uuid7(), processor, entry.processor.version),
        ).fetchone()
        if row is None:
            return None
        return Claim(
            row["user_id"],
            Task.model_validate(row),
            row["claim_id"],
            row["policy_revision"],
            entry.delivery,
        )


def _authorized(conn: Connection[DictRow], claim: Claim) -> Processor | None:
    # 与停用、手工请求统一锁序；旧租约在重试后也不能再提交。
    entry = registered(conn, claim.task.processor)
    if (
        not entry
        or entry.delivery != claim.delivery
        or entry.processor.version != claim.task.processor_version
    ):
        return None
    policy = read_policy(conn, claim.user_id, entry, write=False)
    if (
        not policy
        or not policy["enabled"]
        or policy["policy_revision"] != claim.policy_revision
    ):
        return None
    if not entry.processor.legacy:
        row = conn.execute(
            "SELECT * FROM raw_data WHERE user_id=%s AND id=%s",
            (claim.user_id, claim.task.raw_data_id),
        ).fetchone()
        if not row:
            return None
        raw = RawData.model_validate(row)
        if not entry.processor.matches(raw) or not permitted(entry, raw, policy):
            return None
    active = conn.execute(
        """SELECT 1 FROM processing_tasks WHERE user_id=%s AND id=%s AND claim_id=%s
        AND processor=%s AND processor_version=%s AND raw_data_id=%s AND policy_revision=%s
        AND status='running' AND lease_until > clock_timestamp() FOR UPDATE""",
        (
            claim.user_id,
            claim.task.id,
            claim.claim_id,
            claim.task.processor,
            claim.task.processor_version,
            claim.task.raw_data_id,
            claim.policy_revision,
        ),
    ).fetchone()
    return entry.processor if active else None


def _proof_matches(conn: Connection[DictRow], digest: bytes) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM used_deliveries WHERE digest=%s", (digest,)
        ).fetchone()
        is not None
    )


def task_authorized(db: Database, claim: Claim, proof: str | None = None) -> bool:
    with db.connect() as conn:
        processor = _authorized(conn, claim)
        if not processor or processor.spec.task_protocol is None:
            return False
        return proof is None or _proof_matches(
            conn, task_delivery(*claim.delivery, proof)
        )


def renew(
    db: Database,
    claim: Claim,
    current: Callable[[], bool],
    deadline: float | None = None,
) -> bool:
    """锁后重算剩余时间，不能让一次心跳把租约延到总截止时间之后。"""
    with db.connect() as conn:
        if not _authorized(conn, claim) or not current():
            return False
        seconds = 60.0 if deadline is None else min(60.0, deadline - time.monotonic())
        if seconds <= 0:
            return False
        updated = conn.execute(
            """UPDATE processing_tasks SET lease_until=statement_timestamp()+%s * interval '1 second'
            WHERE user_id=%s AND id=%s AND claim_id=%s AND status='running'
            AND lease_until > clock_timestamp()""",
            (seconds, claim.user_id, claim.task.id, claim.claim_id),
        )
        if updated.rowcount != 1 or not current():
            conn.rollback()
            return False
        return True


def authorized_source(db: Database, claim: Claim) -> RawData | None:
    with db.connect() as conn:
        if not _authorized(conn, claim):
            return None
        row = conn.execute(
            "SELECT * FROM raw_data WHERE user_id=%s AND id=%s",
            (claim.user_id, claim.task.raw_data_id),
        ).fetchone()
        return RawData.model_validate(row) if row else None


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


def validate_block(db: Database, claim: Claim, rows: Rows) -> int:
    """短事务检查候选，返回渲染后的字节数。此时不创建记录或修改任务。"""
    with db.connect() as conn:
        processor = _authorized(conn, claim)
        if not processor or processor.spec.task_protocol != "1.1":
            raise PermissionError("inactive staging claim")
        return sum(
            len(text.encode()) for _, text in validated_rows(conn, processor, rows)
        )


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


def finish(
    db: Database,
    claim: Claim,
    rows: Rows | Candidates,
    current: Callable[[], bool] | None = None,
) -> bool:
    """不为计算或等分块持锁。只在最后的事务中逐块写入，失败时连同成功状态一起回滚。"""

    def authorize(conn: Connection[DictRow]) -> Processor | None:
        processor = _authorized(conn, claim)
        if (
            processor
            and isinstance(rows, Candidates)
            and processor.spec.task_protocol != "1.1"
        ):
            return None
        return processor

    return publish(db, claim, rows, authorize, current)


def publish(
    db: Database,
    claim: ClaimedTask,
    rows: Rows | Candidates,
    authorize: Callable[[Connection[DictRow]], Processor | None],
    current: Callable[[], bool] | None,
) -> bool:
    """调用方按通道锁定并核验本次尝试；两种通道共享下面的全部发布校验和事务。"""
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
            if current is not None and not current():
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
        if changed.rowcount != 1 or (current is not None and not current()):
            conn.rollback()
            return False
        return True


def fail_claim(db: Database, claim: Claim, reason: str) -> None:
    with db.connect() as conn:
        if _authorized(conn, claim):
            conn.execute(
                """UPDATE processing_tasks SET status='failed', failure=%s,
                claim_id=NULL, lease_until=NULL,updated_at=clock_timestamp() WHERE user_id=%s AND id=%s""",
                (reason, claim.user_id, claim.task.id),
            )
