"""处理任务：由 Core 选定来源、账号、生产者和批次。只允许受信的本地适配器。"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field

from common import Identifier, Timestamp
from database import Database
from errors import NOT_FOUND, ApiError, ErrorDefinition
from raw_models import RawData

DISABLED = ErrorDefinition("processor-disabled", "处理器未启用", 403)
STALE = ErrorDefinition("processor-policy-conflict", "启用状态已变化，请重新读取", 409)
MISMATCH = ErrorDefinition("processor-mismatch", "处理器不适用于该原始数据", 422)
CONFLICT = ErrorDefinition(
    "processing-conflict", "已有在途任务、重试条件不符或请求标识冲突", 409
)


@dataclass(frozen=True)
class Processor:
    id: str
    version: str
    raw_type: str
    raw_format: str | None
    run: Callable[[bytes], list[dict[str, object]]] | None
    service: str
    media_types: tuple[str, ...] = ()
    stream_service: str | None = None

    def matches(self, raw: RawData) -> bool:
        return (
            raw.type == self.raw_type
            and raw.format == self.raw_format
            and (not self.media_types or raw.media_type in self.media_types)
        )


def _local_extract(source: bytes) -> list[dict[str, object]]:
    # 仅供阶段 C 单次命令。Tenon Core 包不携带处理器业务代码。
    from conversation_processor import extract

    return extract(source)


CONVERSATION = Processor(
    "demo.conversation.main",
    "0.1.0",
    "agent_conversation",
    "demo.conversation.v1",
    _local_extract,
    "demo.processor",
)
AUDIO = Processor(
    "demo.audio.main",
    "0.1.0",
    "audio",
    None,
    None,
    "demo.audio_probe",
    ("audio/mp4", "audio/wav"),
    "ear.streams",
)
SEGMENTS = Processor(
    "demo.segments.main",
    "0.1.0",
    "audio",
    None,
    None,
    "demo.audio_segments",
    AUDIO.media_types,
    "ear.decode_input",
)
SPEECH = Processor(
    "demo.speech.main",
    "0.1.0",
    "audio",
    None,
    None,
    "demo.speech",
    AUDIO.media_types,
    "ear.speech_input",
)
PROCESSORS = {item.id: item for item in (CONVERSATION, AUDIO, SEGMENTS, SPEECH)}


def audio_delivery(installation: UUID, revision: UUID, proof: str) -> bytes:
    return hashlib.sha256(
        b"ear.audio.v1\0" + installation.bytes + revision.bytes + proof.encode()
    ).digest()


def installation(
    conn: Connection[DictRow], processor: Processor
) -> tuple[UUID, UUID] | None:
    row = conn.execute(
        """SELECT installation_id,app_revision FROM module_installations
        WHERE id=%s AND definition->>'role'='processor' AND definition->>'version'=%s FOR SHARE""",
        (processor.id, processor.version),
    ).fetchone()
    return (row["installation_id"], row["app_revision"]) if row else None


def _installed(conn: Connection[DictRow], processor: Processor) -> None:
    if installation(conn, processor) is None:
        raise ApiError(NOT_FOUND)


def resolve(name: str) -> Processor:
    if name not in PROCESSORS:
        raise ApiError(NOT_FOUND)
    return PROCESSORS[name]


class Access(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(
        strict=True, description="是否授权自动处理此后首次上传的匹配原件"
    )
    policy_revision: Identifier | None = Field(
        description="当前策略修订；尚未设置为 null"
    )


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: Identifier = Field(description="此操作的 UUIDv7，超时重发必须保持不变")
    policy_revision: Identifier = Field(description="当前已启用的策略修订")
    retry_processing_id: Identifier | None = Field(
        description="null 表示新批次；非空只重试该失败批次"
    )


class Task(BaseModel):
    id: Identifier = Field(description="处理批次 ID，对应记录的 processing_id")
    raw_data_id: Identifier = Field(description="唯一来源原始数据 ID")
    processor: str = Field(description="执行模块 ID")
    processor_version: str = Field(description="任务锁定的模块版本")
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"] = Field(
        description="等待、执行中、成功、失败或已取消"
    )
    attempts: int = Field(description="累计领取次数，含中断和重试")
    result_count: int | None = Field(
        description="成功提交时的记录数，成功可以为零；否则为 null"
    )
    failure: str | None = Field(description="失败分类，非失败时为 null，不含原文")
    created_at: Timestamp = Field(description="首次排队时间")
    updated_at: Timestamp = Field(description="最近状态变更时间")


class Latest(BaseModel):
    latest: Task | None = Field(
        description="最近创建批次；尚无任务为 null，不代表成功零条"
    )


def access(
    db: Database, user_id: int, processor: Processor, change: Access | None = None
) -> Access:
    with db.connect() as conn:
        return access_in_transaction(conn, user_id, processor, change)


def access_in_transaction(
    conn: Connection[DictRow], user_id: int, processor: Processor, change: Access | None
) -> Access:
    _installed(conn, processor)
    key = (user_id, processor.id)
    if change is None:
        row = conn.execute(
            "SELECT enabled, policy_revision FROM processor_access WHERE user_id=%s AND processor=%s",
            key,
        ).fetchone()
        return (
            Access.model_validate(row)
            if row
            else Access(enabled=False, policy_revision=None)
        )
    revision = uuid7()
    if change.policy_revision is None:
        row = conn.execute(
            """INSERT INTO processor_access(user_id,processor,enabled,policy_revision)
            VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING enabled, policy_revision""",
            (*key, change.enabled, revision),
        ).fetchone()
    else:
        row = conn.execute(
            """UPDATE processor_access SET enabled=%s,
            policy_revision=CASE WHEN enabled=%s THEN policy_revision ELSE %s END
            WHERE user_id=%s AND processor=%s AND policy_revision=%s RETURNING enabled,policy_revision""",
            (
                change.enabled,
                change.enabled,
                revision,
                *key,
                change.policy_revision,
            ),
        ).fetchone()
    if row is None:
        raise ApiError(STALE)
    if not change.enabled:
        conn.execute(
            """UPDATE processing_tasks SET status='cancelled', claim_id=NULL, lease_until=NULL, updated_at=clock_timestamp()
            WHERE user_id=%s AND processor=%s AND status IN ('queued','running')""",
            key,
        )
    return Access.model_validate(row)


def _enqueue(
    conn: Connection[DictRow], raw: RawData, processor: Processor, revision: UUID
) -> Task:
    row = conn.execute(
        """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision)
        VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *""",
        (raw.user_id, uuid7(), raw.id, processor.id, processor.version, revision),
    ).fetchone()
    if not row:
        raise ApiError(CONFLICT)
    return Task.model_validate(row)


def enqueue_upload(conn: Connection[DictRow], raw: RawData) -> None:
    # 仅首次收件；不在重传、启用或重启时扫描旧数据。
    for processor in PROCESSORS.values():
        if processor.matches(raw) and installation(conn, processor) is not None:
            row = conn.execute(
                """SELECT policy_revision FROM processor_access
                WHERE user_id=%s AND processor=%s AND enabled FOR SHARE""",
                (raw.user_id, processor.id),
            ).fetchone()
            if row:
                _enqueue(conn, raw, processor, row["policy_revision"])


def task_by_id(db: Database, user_id: int, processing_id: UUID) -> Task:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM processing_tasks WHERE user_id=%s AND id=%s",
            (user_id, processing_id),
        ).fetchone()
        if not row:
            raise ApiError(NOT_FOUND)
        return Task.model_validate(row)


def latest_task(
    db: Database, user_id: int, raw_id: UUID, processor: Processor
) -> Latest:
    with db.connect() as conn:
        _installed(conn, processor)
        if not conn.execute(
            "SELECT 1 FROM raw_data WHERE user_id=%s AND id=%s", (user_id, raw_id)
        ).fetchone():
            raise ApiError(NOT_FOUND)
        row = conn.execute(
            """SELECT * FROM processing_tasks WHERE user_id=%s AND raw_data_id=%s AND processor=%s
            ORDER BY created_at DESC,id DESC LIMIT 1""",
            (user_id, raw_id, processor.id),
        ).fetchone()
        return Latest(latest=Task.model_validate(row) if row else None)


def request_run(
    db: Database, user_id: int, raw_id: UUID, processor: Processor, request: RunRequest
) -> Task:
    with db.connect() as conn:
        _installed(conn, processor)
        # 同账号、同模块的手工请求在策略行串行；先检查当前授权，再查去重回执。
        policy = conn.execute(
            "SELECT * FROM processor_access WHERE user_id=%s AND processor=%s FOR UPDATE",
            (user_id, processor.id),
        ).fetchone()
        if not policy or not policy["enabled"]:
            raise ApiError(DISABLED)
        if policy["policy_revision"] != request.policy_revision:
            raise ApiError(STALE)
        previous = conn.execute(
            """SELECT t.*, r.retry, r.policy_revision AS requested_revision FROM processing_requests r
            JOIN processing_tasks t ON t.user_id=r.user_id AND t.id=r.processing_id
            WHERE r.user_id=%s AND r.request_id=%s""",
            (user_id, request.request_id),
        ).fetchone()
        retry = request.retry_processing_id
        if previous:
            if (
                previous["processor"] != processor.id
                or previous["raw_data_id"] != raw_id
                or previous["requested_revision"] != request.policy_revision
                or (previous["id"] if previous["retry"] else None) != retry
            ):
                raise ApiError(CONFLICT)
            return Task.model_validate(previous)
        source = conn.execute(
            "SELECT * FROM raw_data WHERE user_id=%s AND id=%s", (user_id, raw_id)
        ).fetchone()
        if not source:
            raise ApiError(NOT_FOUND)
        raw = RawData.model_validate(source)
        if not processor.matches(raw):
            raise ApiError(MISMATCH)
        if retry is None:
            task = _enqueue(conn, raw, processor, request.policy_revision)
        else:
            updated = conn.execute(
                """UPDATE processing_tasks SET status='queued',failure=NULL,updated_at=clock_timestamp()
                WHERE user_id=%s AND id=%s AND raw_data_id=%s AND processor=%s AND processor_version=%s
                AND policy_revision=%s AND status='failed' AND NOT EXISTS (
                    SELECT 1 FROM processing_tasks WHERE user_id=%s AND raw_data_id=%s AND processor=%s AND status IN ('queued','running'))
                RETURNING *""",
                (
                    user_id,
                    retry,
                    raw_id,
                    processor.id,
                    processor.version,
                    request.policy_revision,
                    user_id,
                    raw_id,
                    processor.id,
                ),
            ).fetchone()
            if not updated:
                raise ApiError(CONFLICT)
            task = Task.model_validate(updated)
        receipt = conn.execute(
            """INSERT INTO processing_requests(user_id,request_id,processing_id,retry,policy_revision)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id""",
            (
                user_id,
                request.request_id,
                task.id,
                retry is not None,
                request.policy_revision,
            ),
        ).fetchone()
        if not receipt:
            raise ApiError(CONFLICT)
        return task
