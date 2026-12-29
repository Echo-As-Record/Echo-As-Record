"""eupho.context：已授权方法的业务参数、公开投影和 RPC 字节预算。"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import NamedTuple
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from src.tenon_rpc import LIMIT, Rejected

from ..common import Identifier
from ..database import Database
from ..modules.models import ModuleName, Object, Permission
from ..processing.batch import (
    BatchPreviewRequest,
    BatchSubmitRequest,
    preview_batch,
    submit_batch,
)
from ..processing.consents import Available, list_processors
from ..processing.history_query import TaskQuery, list_tasks
from ..processing.live_api import RunRequest, submit_processing
from ..processing.outcomes import history
from ..processing.runtime import ProcessorRuntime
from ..raw_data.query import RawQuery, list_raw_data
from ..raw_data.storage import get_record as raw_metadata
from ..records.models import RecordQuery
from ..records.storage import list_records

PAGE_BYTES = 768 * 1024
_ID = TypeAdapter(Identifier)


def _compact(body: Object) -> bytes:
    return json.dumps(
        body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def encoded_body(body: Object) -> bytes:
    # 预检业务对象而非完整的 RPC 帧；给宿主留出信封空间。
    data = _compact({"jsonrpc": "2.0", **body}) + b"\n"
    if len(data) > LIMIT:
        raise ValueError("oversized RPC body")
    return data


class _Page:
    """每个候选只编码一次；预算包含应用实际收到的字段、逗号和末条游标。"""

    def __init__(self) -> None:
        self.used = 0
        self.items: list[Object] = []

    def fits(self, row: BaseModel, cursor: str | None) -> bool:
        item = row.model_dump(
            mode="json", exclude={"user_id"}, exclude_none=isinstance(row, Available)
        )
        try:
            size = len(_compact(item)) + (1 if self.items else 0)
        except ValueError:
            raise Rejected("input-too-large") from None
        envelope = encoded_body({"items": [], "next_cursor": cursor})
        if self.used + size + len(envelope) > PAGE_BYTES:
            if not self.items:
                raise Rejected("input-too-large")
            return False
        self.used += size
        self.items.append(item)
        return True

    def result(self, cursor: str | None) -> Object:
        return {"items": self.items, "next_cursor": cursor}


def read_record_page(db: Database, user: int, query: RecordQuery) -> Object:
    page = _Page()
    return page.result(list_records(db, user, query, fits=page.fits).next_cursor)


class _ProcessorQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cursor: ModuleName | None = None
    limit: int = Field(default=20, ge=1, le=100)


def _processor_page(rows: list[Available], query: _ProcessorQuery) -> Object:
    # 目录每次重新按本人获取，按模块 ID 升序续读。ID 仅是位置，不是授权凭据。
    page = _Page()
    cursor = None
    for index, row in enumerate(rows):
        if query.cursor is not None and row.id <= query.cursor:
            continue
        after = row.id if index + 1 < len(rows) else None
        if not page.fits(row, after):
            break
        cursor = after
        if len(page.items) == query.limit:
            break
    return page.result(cursor)


class Operation(NamedTuple):
    required: frozenset[Permission]
    key: str
    parse: Callable[[object], BaseModel | UUID]
    optional: bool = False

    def validate(self, args: Object) -> BaseModel | UUID:
        if self.optional and set(args) == {"user_context"}:
            return self.parse({})
        if set(args) != {"user_context", self.key}:
            raise Rejected("invalid-input")
        try:
            return self.parse(args[self.key])
        except ValidationError:
            raise Rejected("invalid-input") from None


# 每个操作同时限定方法权限与参数，批量预览会发现从未产生任务的原件。
_TASKS: frozenset[Permission] = frozenset({"processing.read"})
_RAW: frozenset[Permission] = frozenset({"raw_data.read_metadata"})
_SUBMIT: frozenset[Permission] = frozenset({"processing.submit"})
OPERATIONS = {
    "read_records": Operation(
        frozenset({"records.read"}), "filter", RecordQuery.model_validate
    ),
    "read_raw_data": Operation(_RAW, "filter", RawQuery.model_validate),
    "get_raw_data": Operation(_RAW, "raw_data_id", _ID.validate_python),
    "read_processors": Operation(
        _TASKS, "filter", _ProcessorQuery.model_validate, optional=True
    ),
    "read_processing": Operation(_TASKS, "filter", TaskQuery.model_validate),
    "get_processing": Operation(_TASKS, "processing_id", _ID.validate_python),
    "submit_processing": Operation(_SUBMIT, "request", RunRequest.model_validate),
    "preview_processing_batch": Operation(
        _TASKS | _RAW, "request", BatchPreviewRequest.model_validate
    ),
    "submit_processing_batch": Operation(
        _TASKS | _RAW | _SUBMIT, "request", BatchSubmitRequest.model_validate
    ),
}


async def dispatch(
    db: Database,
    user: int,
    runtime: ProcessorRuntime | None,
    method: str,
    request: BaseModel | UUID,
    recheck: Callable[[], Awaitable[None]],
) -> Object:
    """身份只取已校验的父调用；处理器绑定和输入授权由公共提交入口再次核对。"""
    if isinstance(request, RecordQuery):
        return await asyncio.to_thread(read_record_page, db, user, request)
    if isinstance(request, RawQuery):
        page = _Page()
        raw = await asyncio.to_thread(list_raw_data, db, user, request, fits=page.fits)
        return page.result(raw.next_cursor)
    if isinstance(request, TaskQuery):
        page = _Page()
        tasks = await asyncio.to_thread(list_tasks, db, user, request, fits=page.fits)
        return page.result(tasks.next_cursor)
    if isinstance(request, UUID):
        if method == "get_raw_data":
            metadata = await asyncio.to_thread(raw_metadata, db, user, request)
            return metadata.model_dump(mode="json", exclude={"user_id"})
        if method == "get_processing":
            detail = await asyncio.to_thread(history, db, user, request)
            return detail.model_dump(mode="json")
    if isinstance(request, _ProcessorQuery):
        rows = await list_processors(db, user, runtime.snapshot if runtime else dict)
        return _processor_page(rows, request)
    if runtime is None:
        raise Rejected("service-unavailable")
    if isinstance(request, RunRequest):
        task = await submit_processing(db, user, runtime.lookup, request)
        return task.model_dump(mode="json")
    if isinstance(request, BatchPreviewRequest):
        preview = await preview_batch(db, user, runtime.snapshot, request)
        return preview.model_dump(mode="json")
    if isinstance(request, BatchSubmitRequest):
        receipt = await submit_batch(db, user, runtime.lookup, request, recheck=recheck)
        return receipt.model_dump(mode="json")
    raise Rejected("permission-denied")
