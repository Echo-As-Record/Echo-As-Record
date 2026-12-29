"""默认仅补无历史的组合。重试、重处理须另选目标，按预览模式和完整清单确认。"""

import asyncio
import hmac
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Literal, LiteralString, Self
from uuid import UUID, uuid7

from fastapi import APIRouter, Request
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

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
from .live_api import (
    Lookup,
    ProcessingItem,
    ReviewedItem,
    RunRequest,
    history_revision,
    reviewed_history,
    submit_processing,
)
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


def _unique(ids: list[UUID]) -> list[UUID]:
    if len(set(ids)) != len(ids):
        raise ValueError("目标 ID 不得重复")
    return ids


type _Targets = Annotated[
    list[Identifier], Field(min_length=1, max_length=_MAX), AfterValidator(_unique)
]
type _Mode = Literal["retry", "reprocess"]


class RetryPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["retry"]
    processor: ModuleName
    processing_ids: _Targets = Field(description="用户选择的失败批次 ID，不得重复")


class ReprocessPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["reprocess"]
    processor: ModuleName
    raw_data_ids: _Targets = Field(
        description="用户选择的已有处理历史的原件 ID，不得重复"
    )


class ReviewedPreview(BaseModel):
    mode: _Mode
    items: list[ReviewedItem] = Field(max_length=_MAX)
    count: int = Field(description="需用户确认的实际项数")
    skipped_ids: list[Identifier] = Field(
        max_length=_MAX, description="未入选的批次或原件 ID，不区分原因"
    )
    has_more: Literal[False] = False
    preview_token: Revision


class ReviewedSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: _Mode
    items: list[ReviewedItem] = Field(min_length=1, max_length=_MAX)
    preview_token: Revision
    confirmed: bool = Field(strict=True, description="本人明确确认后传 true")
    confirmed_count: int = Field(
        strict=True, ge=1, le=_MAX, description="本人确认的清单项数"
    )

    @model_validator(mode="after")
    def check_confirmation(self) -> Self:
        if not self.confirmed or self.confirmed_count != len(self.items):
            raise ValueError("须确认操作和清单的准确项数")
        return self


PreviewRequest = BatchPreviewRequest | RetryPreviewRequest | ReprocessPreviewRequest
SubmitRequest = BatchSubmitRequest | ReviewedSubmitRequest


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


def _token(
    db: Database, user: int, items: Sequence[ProcessingItem], mode: _Mode | None = None
) -> str:
    # 旧清单保持原签名；新清单还绑定操作种类和由完整清单确定的数量。
    body = [
        "processing-batch-v1" if mode is None else f"processing-batch-v2:{mode}",
        str(db.instance_id),
        user,
        [item.model_dump(mode="json") for item in items],
    ]
    return hmac.digest(
        db.cursor_key, json.dumps(body, sort_keys=True).encode(), "sha256"
    ).hex()


def _candidates(
    conn: Connection[DictRow],
    user: int,
    online: dict[str, DescribedProcessor],
    request: PreviewRequest,
) -> list[DictRow]:
    declared = [
        {"name": name, "inputs": grants.encode(grants.atoms(entry.description.spec))}
        for name, entry in online.items()
        if request.processor is None or name == request.processor
    ]
    params = request.model_dump()
    params.update(declared=Jsonb(declared), user=user, take=_MAX)
    scope: LiteralString
    if isinstance(request, BatchPreviewRequest):
        params["take"] = request.limit + 1
        scope = """(%(start)s::timestamptz IS NULL OR r.started_at >= %(start)s OR r.ended_at > %(start)s)
              AND (%(end)s::timestamptz IS NULL OR r.started_at < %(end)s)
              AND NOT EXISTS (SELECT 1 FROM processing_tasks t WHERE t.user_id=r.user_id
                              AND t.raw_data_id=r.id AND t.processor=p.processor)"""
    elif isinstance(request, RetryPreviewRequest):
        scope = """r.id IN (SELECT raw_data_id FROM processing_tasks WHERE user_id=%(user)s
                          AND processor=%(processor)s AND id=ANY(%(processing_ids)s))"""
    else:
        scope = "r.id=ANY(%(raw_data_ids)s)"
    # 与 grants.permits 一致：原件的格式、媒体类型各自可精确匹配或命中通配符。
    return conn.execute(
        f"""SELECT r.id, p.processor, p.policy_revision
            FROM raw_data r JOIN processor_access p ON p.user_id=r.user_id AND p.enabled
            JOIN jsonb_to_recordset(%(declared)s) AS d(name text, inputs text[]) ON d.name=p.processor
            CROSS JOIN LATERAL (SELECT ARRAY[
                r.type || '|*|*', r.type || '|*|' || coalesce(r.media_type, '-'),
                r.type || '|' || coalesce(r.format, '-') || '|*',
                r.type || '|' || coalesce(r.format, '-') || '|' || coalesce(r.media_type, '-')
            ] AS inputs) AS m
            WHERE r.user_id=%(user)s AND m.inputs && d.inputs AND m.inputs && p.approved_inputs
              AND {scope}
            ORDER BY r.started_at DESC, r.id DESC, p.processor LIMIT %(take)s""",
        params,
    ).fetchall()


def _review(
    db: Database,
    user: int,
    online: dict[str, DescribedProcessor],
    request: RetryPreviewRequest | ReprocessPreviewRequest,
    rows: list[DictRow],
    history: dict[UUID, DictRow],
) -> ReviewedPreview:
    name = request.processor
    retry = isinstance(request, RetryPreviewRequest)
    targets = request.processing_ids if retry else request.raw_data_ids
    selected: dict[UUID, ReviewedItem] = {}
    revision = None
    for row in rows:
        latest = history.get(row["id"])
        if not latest:
            continue
        if retry and (
            latest["id"] not in targets
            or latest["status"] != "failed"
            or latest["processor_version"] != online[name].binding.provider_version
            or latest["policy_revision"] != row["policy_revision"]
        ):
            continue
        if revision is None:
            revision = consent_revision(
                db, user, name, row["policy_revision"], online[name]
            )
        selected[latest["id"] if retry else row["id"]] = ReviewedItem(
            raw_data_id=row["id"],
            processor=name,
            request_id=uuid7(),
            policy_revision=revision,
            processing_id=latest["id"],
            history_revision=history_revision(latest),
        )
    items = [selected[key] for key in targets if key in selected]
    return ReviewedPreview(
        mode=request.mode,
        count=len(items),
        items=items,
        skipped_ids=[key for key in targets if key not in selected],
        preview_token=_token(db, user, items, request.mode),
    )


def _preview(
    db: Database,
    user: int,
    online: dict[str, DescribedProcessor],
    request: PreviewRequest,
) -> BatchPreview | ReviewedPreview:
    with db.connect() as conn:
        rows = _candidates(conn, user, online, request)
        if not isinstance(request, BatchPreviewRequest):
            history = reviewed_history(
                conn, user, request.processor, [r["id"] for r in rows]
            )
            return _review(db, user, online, request, rows, history)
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
    db: Database, user: int, snapshot: Admitted, request: PreviewRequest
) -> BatchPreview | ReviewedPreview:
    if (
        isinstance(request, BatchPreviewRequest)
        and request.start is not None
        and request.end is not None
        and request.start >= request.end
    ):
        raise ApiError(INVALID_TIME_RANGE)
    return await asyncio.to_thread(_preview, db, user, snapshot(), request)


async def submit_batch(
    db: Database,
    user: int,
    lookup: Lookup,
    request: SubmitRequest,
    *,
    recheck: Callable[[], Awaitable[None]] | None = None,
) -> BatchResult:
    mode = request.mode if isinstance(request, ReviewedSubmitRequest) else None
    if not hmac.compare_digest(
        request.preview_token, _token(db, user, request.items, mode)
    ):
        raise ApiError(CONFLICT)
    results: list[ItemResult] = []
    for item in request.items:
        # 调用方失去授权应立即中断，不能吞作某一项处理器的拒绝。
        if recheck is not None:
            await recheck()
        run = RunRequest(
            raw_data_id=item.raw_data_id,
            processor=item.processor,
            request_id=item.request_id,
            policy_revision=item.policy_revision,
            retry_processing_id=item.processing_id
            if mode == "retry" and isinstance(item, ReviewedItem)
            else None,
        )
        try:
            task = await submit_processing(db, user, lookup, run, batch_item=item)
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
        summary="预览本人补处理、失败重试或重处理清单",
        responses=problem_responses(*errors, INVALID_TIME_RANGE),
    )
    async def preview(
        request: PreviewRequest,
        http: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> BatchPreview | ReviewedPreview:
        """默认只补无历史的组合；显式重试或重处理须指定在线处理器和最多 100 个目标。预览不排队。"""
        await strict_body(http)
        return await preview_batch(db, user.id, snapshot, request)

    @router.post(
        "/processing/batch",
        summary="提交本人确认的批量处理清单",
        responses=problem_responses(*errors, CONFLICT),
    )
    async def submit(
        request: SubmitRequest,
        http: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> BatchResult:
        """只提交原预览清单；逐项复查资格、独立受理，重发不重复创建批次。不自动重试或补扫。"""
        await strict_body(http)
        return await submit_batch(db, user.id, lookup, request)

    return router
