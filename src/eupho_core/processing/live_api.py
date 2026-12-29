"""dev0-3：本人处理历史与显式重处理。只在提交时依赖当前在线绑定。"""

import asyncio
import hashlib
import hmac
import json
from collections.abc import Callable
from typing import Annotated
from uuid import UUID, uuid7

from fastapi import APIRouter, Query, Request
from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field

from ..auth import ActiveDatabase, CurrentUser
from ..common import Identifier
from ..database import Database
from ..event_query import INVALID_CURSOR
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    NOT_FOUND,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    problem_responses,
)
from ..http.json_body import strict_body
from ..modules.models import ModuleName
from ..raw_data.models import RawData
from . import grants
from .capabilities import DescribedProcessor
from .consents import UNAVAILABLE, Revision, consent_revision
from .history_query import TaskPage, TaskQuery, list_tasks
from .live_tasks import LiveRun
from .outcomes import TaskDetail, history, project_task
from .tasks import CONFLICT, DISABLED, INPUT_DENIED, MISMATCH, STALE

_READ = (UNAUTHORIZED, NOT_FOUND, VALIDATION_ERROR)


type Lookup = Callable[[str], tuple[DescribedProcessor, LiveRun] | None]


class ProcessingItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    raw_data_id: Identifier = Field(description="本人原始数据的 UUIDv7")
    processor: ModuleName = Field(description="在线处理器的完整三段式模块 ID")
    request_id: Identifier = Field(description="操作 UUIDv7，超时重发须保持不变")
    policy_revision: Revision = Field(description="在线处理器目录中本次绑定的授权修订")


class ReviewedItem(ProcessingItem):
    processing_id: Identifier = Field(description="本组合预览时最新的历史批次")
    history_revision: Revision = Field(description="预览时的处理历史校验值")


def reviewed_history(
    conn: Connection[DictRow], user: int, processor: str, raw_ids: list[UUID]
) -> dict[UUID, DictRow]:
    """仅保留有历史且无在途的组合；批次和领取次数只增不减，防止重试后再次失败仍命中旧预览。"""
    rows = conn.execute(
        """SELECT DISTINCT ON (raw_data_id) raw_data_id,id,status,processor_version,policy_revision,
                  updated_at, count(*) OVER w AS batches, sum(attempts) OVER w AS attempts,
                  max(updated_at) OVER w AS changed, bool_or(status IN ('queued','running')) OVER w AS busy
           FROM processing_tasks WHERE user_id=%s AND processor=%s AND raw_data_id=ANY(%s)
           WINDOW w AS (PARTITION BY raw_data_id)
           ORDER BY raw_data_id,created_at DESC,id DESC""",
        (user, processor, raw_ids),
    )
    return {row["raw_data_id"]: row for row in rows if not row["busy"]}


def history_revision(row: DictRow) -> str:
    return hashlib.sha256(
        json.dumps(row, sort_keys=True, default=str).encode()
    ).hexdigest()


class RunRequest(ProcessingItem):
    retry_processing_id: Identifier | None = Field(
        description="null 创建新批次；否则只重试指定失败批次"
    )


def _record_request(
    conn: Connection[DictRow],
    run: LiveRun,
    raw: RawData,
    revision: UUID,
    request: RunRequest,
    batch_item: ProcessingItem | None,
) -> TaskDetail:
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

    # 策略行锁串行化全部入口。原回执优先，否则只接受预览时确认的历史状态。
    if isinstance(batch_item, ReviewedItem):
        latest = reviewed_history(conn, raw.user_id, processor.id, [raw.id]).get(raw.id)
        if (
            latest is None
            or latest["id"] != batch_item.processing_id
            or history_revision(latest) != batch_item.history_revision
        ):
            raise ApiError(CONFLICT)
    elif (
        batch_item is not None
        and conn.execute(
            "SELECT 1 FROM processing_tasks WHERE user_id=%s AND raw_data_id=%s AND processor=%s LIMIT 1",
            (raw.user_id, raw.id, processor.id),
        ).fetchone()
    ):
        raise ApiError(CONFLICT)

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
        # 重试保留累计次数，并绑定本次运行。
        row = conn.execute(
            """UPDATE processing_tasks t SET status='queued',failure=NULL,run_id=%s,updated_at=clock_timestamp()
               WHERE user_id=%s AND id=%s AND raw_data_id=%s AND processor=%s AND processor_version=%s
               AND policy_revision=%s AND status='failed' AND NOT EXISTS (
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
    candidate: DescribedProcessor,
    run: LiveRun,
    request: RunRequest,
    batch_item: ProcessingItem | None,
) -> TaskDetail:
    processor = run.processor
    with db.connect() as conn:
        if not run.enter(conn):
            raise ApiError(UNAVAILABLE)
        source = conn.execute(
            "SELECT * FROM raw_data WHERE user_id=%s AND id=%s",
            (user, request.raw_data_id),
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
        task = _record_request(conn, run, raw, revision, request, batch_item)
        if not run.active():
            raise ApiError(UNAVAILABLE)
        return task


async def submit_processing(
    db: Database,
    user: int,
    lookup: Lookup,
    request: RunRequest,
    *,
    batch_item: ProcessingItem | None = None,
) -> TaskDetail:
    # 目录只在事件循环读取一次。工作线程复查冻结的运行资格，绝不改投后继者。
    processor_id = request.processor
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
        _submit, db, user, candidate, run, request, batch_item
    )


def task_router(lookup: Lookup) -> APIRouter:
    router = APIRouter(tags=["处理任务"])

    @router.get(
        "/processing/{processing_id}",
        summary="按批次查询本人处理历史",
        responses=problem_responses(*_READ),
    )
    def detail(
        processing_id: Identifier, db: ActiveDatabase, user: CurrentUser
    ) -> TaskDetail:
        """只返回本人的历史批次，不要求模块在线。部分成功时包含可定位的缺口明细。"""
        return history(db, user.id, processing_id)

    @router.get(
        "/processing",
        summary="查询本人的处理批次列表",
        response_description="处理批次和下一页游标",
        responses=problem_responses(*_READ, INVALID_CURSOR),
    )
    def browse(
        query: Annotated[TaskQuery, Query()], db: ActiveDatabase, user: CurrentUser
    ) -> TaskPage:
        """包含离线和退役处理器的历史，默认按创建时间、批次 ID 倒序。
        部分成功只返回统计，缺口明细见批次详情。指定 raw_data_id 时须有本人原件，否则返回 404。分页不是快照，状态可能变化。
        """
        return list_tasks(db, user.id, query)

    @router.post(
        "/processing",
        summary="显式重处理或重试失败批次",
        responses=problem_responses(
            *_READ,
            BAD_REQUEST,
            INVALID_JSON,
            UNSUPPORTED_MEDIA_TYPE,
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
        request: RunRequest, http: Request, db: ActiveDatabase, user: CurrentUser
    ) -> TaskDetail:
        """按当前在线修订申请明确的新批次或重试失败批次；部分成功只能新建批次。同请求 ID 不重复执行。"""
        await strict_body(http)
        return await submit_processing(db, user.id, lookup, request)

    return router
