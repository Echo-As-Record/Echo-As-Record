"""一次领取一件任务。解析在事务外完成；这里不启动进程、不向模块交付用户令牌。"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json
from pydantic import BaseModel, ConfigDict, model_validator

from common import Timestamp
from database import Database
from errors import ApiError
from processing import (
    AUDIO,
    CONVERSATION,
    PROCESSORS,
    SEGMENTS,
    SPEECH,
    Task,
    audio_delivery,
    installation,
)
from raw_models import DataType, FormatName, RawData
from raw_storage import verified_file
from record_format import render_content
from record_models import Content, Data
from record_storage import read_format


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


def recover_expired(db: Database, processor: str | None = None) -> int:
    """独立清扫，不领取、不重新排队。单次执行器只清理自己能处理的类型。"""
    with db.connect() as conn:
        return conn.execute(
            """UPDATE processing_tasks SET status='failed', failure='interrupted',
            claim_id=NULL, lease_until=NULL, updated_at=clock_timestamp()
            WHERE status='running' AND lease_until <= clock_timestamp()
            AND (%s::text IS NULL OR processor=%s)""",
            (processor, processor),
        ).rowcount


def claim_next(db: Database, processor: str = CONVERSATION.id) -> Claim | None:
    with db.connect() as conn:
        delivery = installation(conn, PROCESSORS[processor])
        if delivery is None:
            return None
        row = conn.execute(
            """UPDATE processing_tasks t SET status='running', claim_id=%s,
            lease_until=clock_timestamp()+interval '60 seconds',updated_at=clock_timestamp(),attempts=attempts+1
            FROM (SELECT user_id,id FROM processing_tasks WHERE status='queued' AND processor=%s
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED) q
            WHERE t.user_id=q.user_id AND t.id=q.id RETURNING t.*""",
            (uuid7(), processor),
        ).fetchone()
        if row is None:
            return None
        return Claim(
            row["user_id"],
            Task.model_validate(row),
            row["claim_id"],
            row["policy_revision"],
            delivery,
        )


def _authorized(conn: Connection[DictRow], claim: Claim) -> bool:
    # 与停用、手工请求统一锁序；旧租约在重试后也不能再提交。
    processor = PROCESSORS.get(claim.task.processor)
    if not processor or installation(conn, processor) != claim.delivery:
        return False
    policy = conn.execute(
        """SELECT 1 FROM processor_access WHERE user_id=%s AND processor=%s
        AND enabled AND policy_revision=%s FOR SHARE""",
        (claim.user_id, claim.task.processor, claim.policy_revision),
    ).fetchone()
    if not policy:
        return False
    return (
        conn.execute(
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
        is not None
    )


def stream_authorized(db: Database, claim: Claim, proof: str | None = None) -> bool:
    with db.connect() as conn:
        if claim.task.processor not in (
            AUDIO.id,
            SEGMENTS.id,
            SPEECH.id,
        ) or not _authorized(conn, claim):
            return False
        if proof is None:
            return True
        return (
            conn.execute(
                "SELECT 1 FROM used_deliveries WHERE digest=%s",
                (audio_delivery(*claim.delivery, proof),),
            ).fetchone()
            is not None
        )


def renew(db: Database, claim: Claim, current: Callable[[], bool]) -> bool:
    """不能续已过期/失效的尝试。进度和总时限由 Core 另外控制。"""
    with db.connect() as conn:
        if not _authorized(conn, claim) or not current():
            return False
        return (
            conn.execute(
                """UPDATE processing_tasks SET lease_until=clock_timestamp()+interval '60 seconds'
            WHERE user_id=%s AND id=%s AND claim_id=%s AND status='running'
            AND lease_until > clock_timestamp()""",
                (claim.user_id, claim.task.id, claim.claim_id),
            ).rowcount
            == 1
        )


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
        if not _authorized(conn, claim):
            return False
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


def run_once(db: Database) -> bool:
    """是否领到任务；单次业务成败由任务状态表述，不打印输入、输出或异常文本。"""
    recover_expired(db, CONVERSATION.id)
    claim = claim_next(db, CONVERSATION.id)
    if claim is None:
        return False
    processor = PROCESSORS.get(claim.task.processor)
    if (
        processor is None
        or processor.run is None
        or processor.version != claim.task.processor_version
    ):
        fail_claim(db, claim, "processor-unavailable")
        return True
    try:
        raw = authorized_source(db, claim)
        if raw is None or not processor.matches(raw):
            fail_claim(db, claim, "source-unavailable")
            return True
        if raw.file_size_bytes > 1024 * 1024:
            fail_claim(db, claim, "input-too-large")
            return True
        with verified_file(db, raw) as stream:
            source = stream.read(1024 * 1024 + 1)
    except ApiError, OSError, ValueError:
        fail_claim(db, claim, "source-unavailable")
        return True
    try:
        rows = processor.run(source)
    except ValueError:
        fail_claim(db, claim, "invalid-input")
        return True
    except RuntimeError, TypeError, ArithmeticError, OSError:
        fail_claim(db, claim, "processor-failed")
        return True
    try:
        finish(db, claim, rows)
    except ValueError, TypeError, RecursionError, LookupError:
        fail_claim(db, claim, "invalid-result")
    return True
