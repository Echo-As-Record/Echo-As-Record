"""仅补处理本人从无历史的组合；预览不保留任务，确认只提交原清单。"""

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable
from uuid import uuid7

from fastapi import APIRouter, Request
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from ..auth import ActiveDatabase, CurrentUser
from ..common import Identifier, Timestamp
from ..database import Database
from ..event_query import INVALID_TIME_RANGE
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    problem_responses,
)
from ..http.json_body import strict_body
from ..modules.models import ModuleName
from . import grants
from .capabilities import DescribedProcessor
from .consents import Admitted, Revision, consent_revision
from .live_api import Lookup, ProcessingItem, RunRequest, submit_processing
from .tasks import CONFLICT

_MAX = 100


class BatchPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    processor: ModuleName | None = Field(
        default=None, description="省略时匹配全部在线处理器"
    )
    start: Timestamp | None = Field(
        default=None, description="原件事件区间重叠下界（含）"
    )
    end: Timestamp | None = Field(
        default=None, description="原件事件区间重叠上界（不含）"
    )
    limit: int = Field(
        default=_MAX, strict=True, ge=1, le=_MAX, description="本次最多预览的组合数"
    )


class BatchPreview(BaseModel):
    items: list[ProcessingItem] = Field(max_length=_MAX)
    has_more: bool = Field(description="预览时是否还有未列出的候选组合")
    preview_token: Revision = Field(description="绑定实例、本人及有序清单，不代表授权")


class BatchSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[ProcessingItem] = Field(
        min_length=1, max_length=_MAX, description="本人确认的完整预览清单"
    )
    preview_token: Revision = Field(description="原预览返回的清单校验值")


class ItemResult(BaseModel):
    request_id: Identifier
    processing_id: Identifier | None = Field(
        description="已受理的处理批次 ID；未受理时为 null"
    )
    error: str | None = Field(description="未受理时的业务错误短码；受理时为 null")


class BatchResult(BaseModel):
    items: list[ItemResult] = Field(
        max_length=_MAX, description="按提交顺序逐项返回，不等待执行完成"
    )


def _token(db: Database, user: int, items: list[ProcessingItem]) -> str:
    body = [
        "processing-batch-v1",
        str(db.instance_id),
        user,
        [item.model_dump(mode="json") for item in items],
    ]
    return hmac.digest(
        db.cursor_key, json.dumps(body, sort_keys=True).encode(), "sha256"
    ).hex()


def _preview(
    db: Database,
    user: int,
    online: dict[str, DescribedProcessor],
    request: BatchPreviewRequest,
) -> BatchPreview:
    declared = [
        {"name": name, "inputs": grants.encode(grants.atoms(entry.description.spec))}
        for name, entry in online.items()
        if request.processor is None or name == request.processor
    ]
    # 与 grants.permits 一致：原件的格式、媒体类型各自可精确匹配或命中通配符。
    # 对声明和本人授权分别取交，避免多条规则重复计数；排除历史后才截取 limit+1。
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT r.id, p.processor, p.policy_revision
            FROM raw_data r JOIN processor_access p ON p.user_id=r.user_id AND p.enabled
            JOIN jsonb_to_recordset(%(declared)s) AS d(name text, inputs text[]) ON d.name=p.processor
            CROSS JOIN LATERAL (SELECT ARRAY[
                r.type || '|*|*', r.type || '|*|' || coalesce(r.media_type, '-'),
                r.type || '|' || coalesce(r.format, '-') || '|*',
                r.type || '|' || coalesce(r.format, '-') || '|' || coalesce(r.media_type, '-')
            ] AS inputs) AS m
            WHERE r.user_id=%(user)s AND m.inputs && d.inputs AND m.inputs && p.approved_inputs
              AND (%(start)s::timestamptz IS NULL OR r.started_at >= %(start)s OR r.ended_at > %(start)s)
              AND (%(end)s::timestamptz IS NULL OR r.started_at < %(end)s)
              AND NOT EXISTS (SELECT 1 FROM processing_tasks t WHERE t.user_id=r.user_id
                              AND t.raw_data_id=r.id AND t.processor=p.processor)
            ORDER BY r.started_at DESC, r.id DESC, p.processor LIMIT %(take)s""",
            {
                "declared": Jsonb(declared),
                "user": user,
                "start": request.start,
                "end": request.end,
                "take": request.limit + 1,
            },
        ).fetchall()
    revisions: dict[str, str] = {}
    items: list[ProcessingItem] = []
    for row in rows[: request.limit]:
        name = row["processor"]
        if name not in revisions:
            revisions[name] = consent_revision(
                db, user, name, row["policy_revision"], online[name]
            )
        items.append(
            ProcessingItem(
                raw_data_id=row["id"],
                processor=name,
                request_id=uuid7(),
                policy_revision=revisions[name],
            )
        )
    return BatchPreview(
        items=items,
        has_more=len(rows) > request.limit,
        preview_token=_token(db, user, items),
    )


async def preview_batch(
    db: Database, user: int, snapshot: Admitted, request: BatchPreviewRequest
) -> BatchPreview:
    if (
        request.start is not None
        and request.end is not None
        and request.start >= request.end
    ):
        raise ApiError(INVALID_TIME_RANGE)
    return await asyncio.to_thread(_preview, db, user, snapshot(), request)


async def submit_batch(
    db: Database,
    user: int,
    lookup: Lookup,
    request: BatchSubmitRequest,
    *,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> BatchResult:
    if not hmac.compare_digest(request.preview_token, _token(db, user, request.items)):
        raise ApiError(CONFLICT)
    results: list[ItemResult] = []
    for item in request.items:
        # 调用方失去授权应立即中断，不能吞作某一项处理器的拒绝。
        if recheck is not None:
            await recheck()
        run = RunRequest(**item.model_dump(), retry_processing_id=None)
        try:
            task = await submit_processing(db, user, lookup, run, only_unprocessed=True)
        except ApiError as exc:
            result = ItemResult(
                request_id=item.request_id,
                processing_id=None,
                error=exc.definition.name,
            )
        else:
            result = ItemResult(
                request_id=item.request_id, processing_id=task.id, error=None
            )
        results.append(result)
    return BatchResult(items=results)


def batch_router(snapshot: Admitted, lookup: Lookup) -> APIRouter:
    router = APIRouter(tags=["处理任务"])
    errors = (
        UNAUTHORIZED,
        BAD_REQUEST,
        CONTENT_TOO_LARGE,
        INVALID_JSON,
        UNSUPPORTED_MEDIA_TYPE,
        VALIDATION_ERROR,
    )

    @router.post(
        "/processing/batch/preview",
        summary="预览本人未处理原件的补处理清单",
        responses=problem_responses(*errors, INVALID_TIME_RANGE),
    )
    async def preview(
        request: BatchPreviewRequest,
        http: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> BatchPreview:
        """按原件事件时间倒序列出最多 100 个在线、获准且无任何历史的组合；不排队。"""
        await strict_body(http)
        return await preview_batch(db, user.id, snapshot, request)

    @router.post(
        "/processing/batch",
        summary="提交本人确认的补处理清单",
        responses=problem_responses(*errors, CONFLICT),
    )
    async def submit(
        request: BatchSubmitRequest,
        http: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> BatchResult:
        """只提交原预览清单；逐项复查资格、独立受理，重发不重复创建批次。不自动重试或补扫。"""
        await strict_body(http)
        return await submit_batch(db, user.id, lookup, request)

    return router
