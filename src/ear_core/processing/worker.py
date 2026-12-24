"""一次领取一件任务。解析在事务外完成；这里不启动进程、不向模块交付用户令牌。"""

import json
import time
from collections.abc import Callable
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
    ADAPTERS,
    RETIRED,
    SPEECH,
    Processor,
    Registration,
    registered,
    task_delivery,
)
from .tasks import Task, audio_delivery, permitted, read_policy


@dataclass(frozen=True)
class Claim:
    user_id: int
    task: Task
    claim_id: UUID
    policy_revision: UUID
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
            (list(ADAPTERS), list(RETIRED)),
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
    if entry.processor.id not in ADAPTERS:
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
        if (
            not processor
            or processor.id in ADAPTERS
            or processor.spec.task_protocol != "1.0"
        ):
            return False
        return proof is None or _proof_matches(
            conn, task_delivery(*claim.delivery, proof)
        )


def stream_authorized(db: Database, claim: Claim, proof: str | None = None) -> bool:
    with db.connect() as conn:
        if claim.task.processor != SPEECH.id or not _authorized(conn, claim):
            return False
        return proof is None or _proof_matches(
            conn, audio_delivery(*claim.delivery, proof)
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


def _insert(
    conn: Connection[DictRow], claim: Claim, item: Result, timezone: str | None
) -> None:
    content = item.content
    if item.format is not None and item.data is not None:
        definition, template = read_format(conn, item.format)
        content = render_content(definition, template, item.data)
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
    rows: list[dict[str, object]],
    current: Callable[[], bool] | None = None,
) -> bool:
    """一次提交所有记录与结果计数，返回 False 表示执行资格已失效。"""
    if (
        len(rows) > 100
        or len(json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
        > 2 * 1024 * 1024
    ):
        raise ValueError
    items = [Result.model_validate(row) for row in rows]
    with db.connect() as conn:
        processor = _authorized(conn, claim)
        if not processor:
            return False
        if any(
            not processor.spec.allows(item.type, item.format, item.evidence)
            for item in items
        ):
            raise ValueError("result outside declared output combinations")
        raw = conn.execute(
            "SELECT timezone FROM raw_data WHERE user_id=%s AND id=%s",
            (claim.user_id, claim.task.raw_data_id),
        ).fetchone()
        if raw is None:
            raise ValueError
        for item in items:
            _insert(conn, claim, item, raw["timezone"])
        changed = conn.execute(
            """UPDATE processing_tasks SET status='succeeded', result_count=%s,
            claim_id=NULL, lease_until=NULL,updated_at=clock_timestamp() WHERE user_id=%s AND id=%s
            AND claim_id=%s AND lease_until>clock_timestamp()""",
            (len(items), claim.user_id, claim.task.id, claim.claim_id),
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
