"""eupho.context：已授权方法的业务参数、公开投影和 RPC 字节预算。"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import NamedTuple, cast
from uuid import UUID

from psycopg.errors import QueryCanceled
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from src.tenon_rpc import LIMIT, Rejected

from ..common import Identifier
from ..database import Database
from ..modules.models import ModuleName, Object, Permission
from ..processing.batch import (
    PreviewRequest,
    SubmitRequest,
    preview_batch,
    submit_batch,
)
from ..processing.consents import Available, list_processors
from ..processing.history_query import TaskQuery, TaskStatsQuery, list_tasks, task_stats
from ..processing.live_api import RunRequest, submit_processing
from ..processing.outcomes import history
from ..processing.runtime import ProcessorRuntime
from ..raw_data.models import FormatName
from ..raw_data.query import RawQuery, RawStatsQuery, list_raw_data, raw_stats
from ..raw_data.storage import get_record as raw_metadata
from ..records.catalog import CatalogQuery, catalog, record_format
from ..records.models import (
    RecordEdit,
    RecordHistogramQuery,
    RecordQuery,
    RecordStatsQuery,
)
from ..records.storage import (
    delete_record,
    get_record,
    list_records,
    record_histogram,
    record_stats,
    update_record,
)
from .raw_files import OpenRawData, PutRawData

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


class _RecordAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    record_id: Identifier
    base_revision: Identifier
    confirmed: bool = Field(strict=True)

    @field_validator("confirmed")
    @classmethod
    def explicit(cls, value: bool) -> bool:
        if not value:
            raise ValueError("必须由用户确认本次操作")
        return value


class _UpdateRecord(_RecordAction):
    changes: RecordEdit


class _FormatRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: FormatName


def _requires_32(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    fields = cast(Object, payload)
    return "ids" in fields or "mode" in fields or isinstance(fields.get("format"), list)


class Operation(NamedTuple):
    required: frozenset[Permission]
    key: str | None
    parse: Callable[[object], BaseModel | UUID]
    optional: bool = False
    since: int = 2

    def validate(self, args: Object, minor: int) -> BaseModel | UUID:
        if minor < self.since:
            raise Rejected("permission-denied")
        payload: object
        if self.key is None:
            payload = {k: v for k, v in args.items() if k != "user_context"}
        elif self.optional and set(args) == {"user_context"}:
            payload = Object()
        elif set(args) == {"user_context", self.key}:
            payload = args[self.key]
        else:
            raise Rejected("invalid-input")
        if minor < 2 and _requires_32(payload):
            raise Rejected("invalid-input")
        try:
            return self.parse(payload)
        except ValidationError:
            raise Rejected("invalid-input") from None


# 每个操作同时限定方法权限与参数，批量预览会发现从未产生任务的原件。
_TASKS: frozenset[Permission] = frozenset({"processing.read"})
_RAW: frozenset[Permission] = frozenset({"raw_data.read_metadata"})
_SUBMIT: frozenset[Permission] = frozenset({"processing.submit"})
_RECORDS: frozenset[Permission] = frozenset({"records.read"})
OPERATIONS = {
    "read_records": Operation(_RECORDS, "filter", RecordQuery.model_validate, since=0),
    "read_raw_data": Operation(_RAW, "filter", RawQuery.model_validate, since=1),
    "get_raw_data": Operation(_RAW, "raw_data_id", _ID.validate_python, since=1),
    "read_processors": Operation(
        _TASKS, "filter", _ProcessorQuery.model_validate, optional=True, since=1
    ),
    "read_processing": Operation(_TASKS, "filter", TaskQuery.model_validate, since=1),
    "get_processing": Operation(_TASKS, "processing_id", _ID.validate_python, since=1),
    "submit_processing": Operation(
        _SUBMIT, "request", RunRequest.model_validate, since=1
    ),
    "preview_processing_batch": Operation(
        _TASKS | _RAW, "request", TypeAdapter(PreviewRequest).validate_python, since=1
    ),
    "submit_processing_batch": Operation(
        _TASKS | _RAW | _SUBMIT,
        "request",
        TypeAdapter(SubmitRequest).validate_python,
        since=1,
    ),
    "get_record": Operation(_RECORDS, "record_id", _ID.validate_python),
    "update_record": Operation(
        frozenset({"records.read", "records.update"}),
        None,
        _UpdateRecord.model_validate,
    ),
    "delete_record": Operation(
        frozenset({"records.delete"}), None, _RecordAction.model_validate
    ),
    "read_record_types": Operation(
        _RECORDS, "filter", CatalogQuery.model_validate, optional=True
    ),
    "read_record_formats": Operation(
        _RECORDS, "filter", CatalogQuery.model_validate, optional=True
    ),
    "get_record_format": Operation(_RECORDS, None, _FormatRef.model_validate),
    "record_stats": Operation(_RECORDS, "filter", RecordStatsQuery.model_validate),
    "record_histogram": Operation(
        _RECORDS, "filter", RecordHistogramQuery.model_validate, since=3
    ),
    "raw_data_stats": Operation(_RAW, "filter", RawStatsQuery.model_validate),
    "processing_stats": Operation(_TASKS, "filter", TaskStatsQuery.model_validate),
    "open_raw_data": Operation(
        frozenset({"raw_data.read_content"}), "request", OpenRawData.model_validate
    ),
    "put_raw_data": Operation(
        frozenset({"raw_data.create"}), "request", PutRawData.model_validate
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
    if isinstance(request, RecordStatsQuery):
        return (await asyncio.to_thread(record_stats, db, user, request)).model_dump(
            mode="json"
        )
    if isinstance(request, RecordHistogramQuery):
        try:
            histogram = await asyncio.to_thread(record_histogram, db, user, request)
        except QueryCanceled:
            raise Rejected("service-unavailable") from None
        return histogram.model_dump(mode="json")
    if isinstance(request, RawStatsQuery):
        return (await asyncio.to_thread(raw_stats, db, user, request)).model_dump(
            mode="json"
        )
    if isinstance(request, TaskStatsQuery):
        return (await asyncio.to_thread(task_stats, db, user, request)).model_dump(
            mode="json"
        )
    if isinstance(request, CatalogQuery):
        names = await asyncio.to_thread(
            catalog,
            db,
            user,
            "type" if method == "read_record_types" else "format",
            request,
        )
        return names.model_dump(mode="json")
    if isinstance(request, _FormatRef):
        schema = await asyncio.to_thread(record_format, db, user, request.format)
        return schema.model_dump(mode="json", by_alias=True)
    if isinstance(request, _UpdateRecord):
        updated = await asyncio.to_thread(
            update_record,
            db,
            user,
            request.record_id,
            request.base_revision,
            request.changes,
        )
        return updated.model_dump(mode="json", exclude={"user_id"})
    if isinstance(request, _RecordAction):
        await asyncio.to_thread(
            delete_record, db, user, request.record_id, request.base_revision
        )
        return {}
    if isinstance(request, UUID):
        if method == "get_record":
            record = await asyncio.to_thread(get_record, db, user, request)
            return record.model_dump(mode="json", exclude={"user_id"})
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
    if isinstance(request, PreviewRequest):
        preview = await preview_batch(db, user, runtime.snapshot, request)
        return preview.model_dump(mode="json")
    if isinstance(request, SubmitRequest):
        receipt = await submit_batch(db, user, runtime.lookup, request, recheck=recheck)
        return receipt.model_dump(mode="json")
    raise Rejected("permission-denied")
