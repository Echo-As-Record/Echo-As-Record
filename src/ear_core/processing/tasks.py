"""处理任务：由 Core 选定来源、账号、生产者和批次。只允许受信的本地适配器。"""

import hashlib
import hmac
from typing import Annotated, Literal
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field

from ..common import Identifier, Timestamp
from ..database import Database
from ..http.errors import NOT_FOUND, ApiError, ErrorDefinition
from ..raw_data.models import RawData
from . import grants
from .registry import (
    ADAPTERS,
    CONVERSATION,
    SPEECH,
    Processor,
    Registration,
    registered,
    registration,
)

__all__ = ["CONVERSATION", "SPEECH"]

INPUT_DENIED = ErrorDefinition(
    "processor-input-denied", "当前输入不在已确认范围内", 403
)
DISABLED = ErrorDefinition("processor-disabled", "处理器未启用", 403)
STALE = ErrorDefinition("processor-policy-conflict", "启用状态已变化，请重新读取", 409)
MISMATCH = ErrorDefinition("processor-mismatch", "处理器不适用于该原始数据", 422)
CONFLICT = ErrorDefinition(
    "processing-conflict", "已有在途任务、重试条件不符或请求标识冲突", 409
)


def module_policy_revision(
    db: Database,
    user: int,
    installation_id: UUID,
    app_revision: UUID,
    policy_revision: UUID | None,
    input_revision: UUID | None = None,
) -> str:
    # 绑定账号、实例、安装和交付，即使策略尚未设置也不能跨范围复用。
    scope = f"module-access:{db.instance_id}:{user}:{installation_id}:{app_revision}:{policy_revision}".encode()
    if input_revision is not None:
        scope += b":" + input_revision.bytes
    return hmac.digest(db.cursor_key, scope, "sha256").hex()


def audio_delivery(installation: UUID, revision: UUID, proof: str) -> bytes:
    return hashlib.sha256(
        b"ear.audio.v1\0" + installation.bytes + revision.bytes + proof.encode()
    ).digest()


def _installed(conn: Connection[DictRow], processor: Processor | str) -> Registration:
    name = processor if isinstance(processor, str) else processor.id
    entry = registered(conn, name)
    if not entry or (isinstance(processor, Processor) and entry.processor != processor):
        raise ApiError(NOT_FOUND)
    return entry


def resolve(name: str) -> Processor:
    # 已弃用的授权路由无法表达范围确认，只能服务原有两个固定适配器。
    if name not in ADAPTERS:
        raise ApiError(NOT_FOUND)
    return ADAPTERS[name]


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
    policy_revision: Identifier | Annotated[str, Field(pattern="^[0-9a-f]{64}$")] = (
        Field(
            description="已启用模块返回的 policy_revision；兼容旧处理器接口的 UUIDv7。"
        )
    )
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
    if processor.id not in ADAPTERS:
        raise ApiError(NOT_FOUND)
    with db.connect() as conn:
        return access_in_transaction(conn, user_id, processor, change)


def access_in_transaction(
    conn: Connection[DictRow],
    user_id: int,
    processor: Processor,
    change: Access | None,
    *,
    confirm_inputs: bool = False,
) -> Access:
    entry = _installed(conn, processor)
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
    if processor.id not in ADAPTERS:
        grants.save_grants(
            conn,
            user_id,
            entry.installation_id,
            processor.spec,
            enabled=change.enabled,
            confirm=confirm_inputs,
        )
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
    # 先按稳定顺序锁定此账号启用的安装，再读开关及范围，避免与升级、撤权交错。
    rows = conn.execute(
        """SELECT m.id,m.installation_id,m.app_revision,m.definition FROM module_installations m JOIN processor_access p ON p.processor=m.id
           WHERE m.definition->>'role'='processor' AND p.user_id=%s AND p.enabled
           ORDER BY m.id FOR SHARE OF m""",
        (raw.user_id,),
    )
    for row in rows:
        entry = registration(row)
        if not entry or not entry.processor.matches(raw):
            continue
        policy = read_policy(conn, raw.user_id, entry, write=False)
        if policy and policy["enabled"] and permitted(entry, raw, policy):
            _enqueue(conn, raw, entry.processor, policy["policy_revision"])


def read_policy(
    conn: Connection[DictRow], user: int, entry: Registration, *, write: bool
) -> DictRow | None:
    # 范围变更与开关在同一事务中操作，且先锁定安装。只在当前安装内查找范围。
    return conn.execute(
        """SELECT p.enabled,p.policy_revision,a.scopes,a.policy_revision AS input_revision
           FROM processor_access p LEFT JOIN module_access a
           ON a.user_id=p.user_id AND a.installation_id=%s
           WHERE p.user_id=%s AND p.processor=%s """
        + ("FOR UPDATE OF p" if write else "FOR SHARE OF p"),
        (entry.installation_id, user, entry.processor.id),
    ).fetchone()


def permitted(entry: Registration, raw: RawData, policy: DictRow) -> bool:
    return entry.processor.id in ADAPTERS or grants.permits(
        grants.decode(policy["scopes"] or []), raw
    )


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
    db: Database, user_id: int, raw_id: UUID, processor: Processor | str
) -> Latest:
    with db.connect() as conn:
        processor = _installed(conn, processor).processor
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
    db: Database,
    user_id: int,
    raw_id: UUID,
    processor: Processor | str,
    request: RunRequest,
) -> Task:
    with db.connect() as conn:
        entry = _installed(conn, processor)
        processor = entry.processor
        policy = read_policy(conn, user_id, entry, write=True)
        if not policy or not policy["enabled"]:
            raise ApiError(DISABLED)
        # 兼容旧 UUID；两种表示均在同一锁内核验，并统一用内部修订去重和入队。
        revision: UUID = policy["policy_revision"]
        supplied = request.policy_revision
        if isinstance(supplied, str):
            if not hmac.compare_digest(
                supplied,
                module_policy_revision(
                    db, user_id, *entry.delivery, revision, policy["input_revision"]
                ),
            ):
                raise ApiError(STALE)
        elif processor.id not in ADAPTERS or supplied != revision:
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
                or previous["requested_revision"] != revision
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
        if not permitted(entry, raw, policy):
            raise ApiError(INPUT_DENIED)
        if retry is None:
            task = _enqueue(conn, raw, processor, revision)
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
                    revision,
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
                revision,
            ),
        ).fetchone()
        if not receipt:
            raise ApiError(CONFLICT)
        return task
