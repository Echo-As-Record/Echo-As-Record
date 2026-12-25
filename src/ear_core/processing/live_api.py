"""dev0-2：本人处理历史与显式重处理。只在提交时依赖当前在线绑定。"""

import asyncio
import hmac
from collections.abc import Callable
from uuid import UUID, uuid7

from fastapi import APIRouter
from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field

from ..auth import ActiveDatabase, CurrentUser
from ..common import Identifier
from ..database import Database
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    problem_responses,
)
from ..modules.models import ModuleName
from ..raw_data.models import RawData
from . import grants
from .capabilities import DescribedProcessor
from .consents import UNAVAILABLE, Revision, consent_revision
from .live_tasks import LiveRun
from .outcomes import RejectedTask, history, project_task
from .tasks import CONFLICT, DISABLED, INPUT_DENIED, MISMATCH, STALE, Task

_PROCESS = "/raw-data/{raw_data_id}/processing/{processor_id}"
_READ = (UNAUTHORIZED, NOT_FOUND, VALIDATION_ERROR)


class Latest(BaseModel):
    latest: Task | RejectedTask | None = Field(
        description="最近创建的批次；尚无批次为 null"
    )


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: Identifier = Field(description="操作 UUIDv7，超时重发须保持不变")
    policy_revision: Revision = Field(description="在线处理器目录中本次绑定的授权修订")
    retry_processing_id: Identifier | None = Field(
        description="null 创建新批次；否则只重试指定失败批次"
    )


def _record_request(
    conn: Connection[DictRow],
    run: LiveRun,
    raw: RawData,
    revision: UUID,
    request: RunRequest,
) -> Task | RejectedTask:
    """已锁定本人策略。回执与任务同事务写入，重发只查询当前状态。"""
    processor = run.processor
    retry = request.retry_processing_id
    previous = conn.execute(
        """SELECT t.*, r.retry, r.policy_revision AS requested_revision FROM processing_requests r
           JOIN processing_tasks t ON t.user_id=r.user_id AND t.id=r.processing_id
           WHERE r.user_id=%s AND r.request_id=%s""",
        (raw.user_id, request.request_id),
    ).fetchone()
    if previous:
        if (
            previous["processor"] != processor.id
            or previous["raw_data_id"] != raw.id
            or previous["processor_version"] != processor.version
            or previous["run_id"] != run.id
            or previous["requested_revision"] != revision
            or previous["policy_revision"] != revision
            or (previous["id"] if previous["retry"] else None) != retry
        ):
            raise ApiError(CONFLICT)
        return project_task(previous)

    if retry is None:
        row = conn.execute(
            """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *""",
            (
                raw.user_id,
                uuid7(),
                raw.id,
                processor.id,
                processor.version,
                revision,
                run.id,
            ),
        ).fetchone()
    else:
        # v4 历史没有运行标记；不能给旧批次推断一次新资格。重试保留累计次数。
        row = conn.execute(
            """UPDATE processing_tasks t SET status='queued',failure=NULL,run_id=%s,updated_at=clock_timestamp()
               WHERE user_id=%s AND id=%s AND raw_data_id=%s AND processor=%s AND processor_version=%s
               AND policy_revision=%s AND run_id IS NOT NULL AND status='failed' AND NOT EXISTS (
                   SELECT 1 FROM processing_tasks a WHERE a.user_id=t.user_id AND a.raw_data_id=t.raw_data_id
                   AND a.processor=t.processor AND a.status IN ('queued','running')) RETURNING *""",
            (
                run.id,
                raw.user_id,
                retry,
                raw.id,
                processor.id,
                processor.version,
                revision,
            ),
        ).fetchone()
    if not row:
        raise ApiError(CONFLICT)
    # 同一账号跨处理器复用请求 ID 也只能成功一次；冲突须回滚刚才的排队。
    receipt = conn.execute(
        """INSERT INTO processing_requests(user_id,request_id,processing_id,retry,policy_revision)
           VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING request_id""",
        (raw.user_id, request.request_id, row["id"], retry is not None, revision),
    ).fetchone()
    if not receipt:
        raise ApiError(CONFLICT)
    return project_task(row)


def _submit(
    db: Database,
    user: int,
    raw_id: UUID,
    candidate: DescribedProcessor,
    run: LiveRun,
    request: RunRequest,
) -> Task | RejectedTask:
    processor = run.processor
    with db.connect() as conn:
        if not run.enter(conn):
            raise ApiError(UNAVAILABLE)
        source = conn.execute(
            "SELECT * FROM raw_data WHERE user_id=%s AND id=%s", (user, raw_id)
        ).fetchone()
        if not source:
            raise ApiError(NOT_FOUND)
        policy = conn.execute(
            """SELECT enabled,policy_revision,approved_inputs FROM processor_access
               WHERE user_id=%s AND processor=%s FOR UPDATE""",
            (user, processor.id),
        ).fetchone()
        if not run.active():
            raise ApiError(UNAVAILABLE)
        if not policy or not policy["enabled"]:
            raise ApiError(DISABLED)
        revision = policy["policy_revision"]
        expected = consent_revision(db, user, processor.id, revision, candidate)
        if not hmac.compare_digest(expected, request.policy_revision):
            raise ApiError(STALE)
        raw = RawData.model_validate(source)
        if not processor.matches(raw):
            raise ApiError(MISMATCH)
        if not grants.permits(grants.decode(policy["approved_inputs"]), raw):
            raise ApiError(INPUT_DENIED)
        task = _record_request(conn, run, raw, revision, request)
        if not run.active():
            raise ApiError(UNAVAILABLE)
        return task


def task_router(
    lookup: Callable[[str], tuple[DescribedProcessor, LiveRun] | None],
) -> APIRouter:
    router = APIRouter(tags=["处理任务"])

    @router.get(
        "/processing/{processing_id}",
        summary="按批次查询本人处理历史",
        responses=problem_responses(*_READ),
    )
    def detail(
        processing_id: Identifier, db: ActiveDatabase, user: CurrentUser
    ) -> Task | RejectedTask:
        """只返回本人的历史批次，不要求模块在线。"""
        return history(db, user.id, processing_id)

    @router.get(
        _PROCESS,
        summary="查询本人原件最近创建的处理批次",
        responses=problem_responses(*_READ),
    )
    def latest(
        raw_data_id: Identifier,
        processor_id: ModuleName,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> Latest:
        """本人原件尚未处理时 latest 为 null，打回与失败分别显示。"""
        with db.connect() as conn:
            if not conn.execute(
                "SELECT 1 FROM raw_data WHERE user_id=%s AND id=%s",
                (user.id, raw_data_id),
            ).fetchone():
                raise ApiError(NOT_FOUND)
            row = conn.execute(
                """SELECT * FROM processing_tasks WHERE user_id=%s AND raw_data_id=%s AND processor=%s
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
                (user.id, raw_data_id, processor_id),
            ).fetchone()
            return Latest(latest=project_task(row) if row else None)

    @router.post(
        _PROCESS,
        summary="显式重处理或重试失败批次",
        responses=problem_responses(
            *_READ,
            BAD_REQUEST,
            INVALID_JSON,
            CONTENT_TOO_LARGE,
            STALE,
            DISABLED,
            INPUT_DENIED,
            CONFLICT,
            MISMATCH,
            UNAVAILABLE,
        ),
    )
    async def submit(
        raw_data_id: Identifier,
        processor_id: ModuleName,
        request: RunRequest,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> Task | RejectedTask:
        """按当前在线修订申请明确的新批次或重试失败批次；同请求 ID 不重复执行。"""
        # 目录只在事件循环读取一次。工作线程复查冻结的运行资格，绝不改投后继者。
        entry = lookup(processor_id)
        if entry is None:
            raise ApiError(UNAVAILABLE)
        candidate, run = entry
        if (
            candidate.binding.provider != processor_id
            or run.processor.id != processor_id
            or candidate.binding.provider_version != run.processor.version
            or candidate.description.spec != run.processor.spec
        ):
            raise ApiError(UNAVAILABLE)
        return await asyncio.to_thread(
            _submit, db, user.id, raw_data_id, candidate, run, request
        )

    return router
