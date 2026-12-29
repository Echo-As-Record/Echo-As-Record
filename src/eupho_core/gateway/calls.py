"""Core 应用网关：一次 HTTP 意图只交给当前获准的 eupho.app 绑定。"""

import asyncio
import json
import secrets
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import cast

from tenon_sdk import Pipe, RpcError

from src.tenon_rpc import LIMIT, Link, Rejected

from ..auth import current_user
from ..database import Database
from ..http.errors import (
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
)
from ..modules.access import DENIED, UNAVAILABLE
from ..modules.bundles import APP_VERSION
from ..modules.catalog import AppDirectory, Entry
from ..modules.description import Application
from ..modules.models import AppCall, AppFailure, Missing, Needs, Object, Permission
from ..records.models import Record, RecordQuery
from ..records.storage import list_records
from .payload import validate_json
from .transfer import Attachment, FileInfo, offer, receive

_RECORD_PAGE_BYTES = 768 * 1024


def _compact(body: Object) -> bytes:
    return json.dumps(
        body, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def _encoded_body(body: Object) -> bytes:
    # 网关预检的是业务对象而非完整的 RPC 帧。沿用原有的大小预算和敏感句柄检查。
    data = _compact({"jsonrpc": "2.0", **body}) + b"\n"
    if len(data) > LIMIT:
        raise ValueError("oversized RPC body")
    return data


def read_record_page(db: Database, user: int, query: RecordQuery) -> Object:
    """在工作线程按应用可见字段计算整页大小，避免反复编码整个前缀。"""
    used = 0

    def fits(record: Record, cursor: str | None) -> bool:
        nonlocal used
        item = record.model_dump(mode="json", exclude={"user_id"})
        # 只编码一次每条记录；另计数组中的逗号和本次实际游标（末页为 null）。
        try:
            size = len(_compact(item)) + (1 if used else 0)
        except ValueError:
            raise Rejected("input-too-large") from None
        envelope = _encoded_body({"items": [], "next_cursor": cursor})
        if used + size + len(envelope) > _RECORD_PAGE_BYTES:
            if not used:
                raise Rejected("input-too-large")
            return False
        used += size
        return True

    page = list_records(db, user, query, fits=fits)
    return page.model_dump(mode="json", exclude={"items": {"__all__": {"user_id"}}})


NOT_EXPORTED = ErrorDefinition("method-not-exported", "目标应用未导出该服务方法", 404)
RUNNING = ErrorDefinition("generation-running", "该日期已有生成任务，请查询进度", 409)
CONFLICT = ErrorDefinition("revision-conflict", "应用内容已改变，请重新加载", 409)
REUSE = ErrorDefinition("request-conflict", "应用请求标识已用于其他参数", 409)
TIMEOUT = ErrorDefinition("deadline-exceeded", "应用请求超时，结果未确认", 504)
BUSY = ErrorDefinition("overloaded", "应用调用繁忙", 429)
BAD_RESULT = ErrorDefinition("invalid-app-result", "应用未返回可确认的结果", 502)
_ERRORS = {
    "generation-running": RUNNING,
    "revision-conflict": CONFLICT,
    "request-conflict": REUSE,
    "not-found": NOT_FOUND,
    "invalid-input": VALIDATION_ERROR,
    "permission-denied": DENIED,
    "overloaded": BUSY,
    "interrupted": TIMEOUT,
    "invalid-result": BAD_RESULT,
}
APP_ERROR = ErrorDefinition("app-error", "应用拒绝了此次业务请求", 422)


@dataclass
class Context:
    """仅需读取记录的方法创建。临时资格不等于账号身份。"""

    user: int
    session: bytes = field(repr=False)
    app: Application = field(repr=False)
    policy: str
    deadline: float
    instance: str | None = None


def _admit(entry: Entry, call: AppCall) -> Needs:
    entry.require(call.app_revision)
    need = entry.module.exports.get(call.method)
    if need is None:
        raise ApiError(NOT_EXPORTED)
    permissions: list[Permission] = [
        p for p in need.permissions if p not in entry.module.granted_permissions
    ]
    granted = {s.id for s in entry.module.granted_scopes}
    scopes = [s for s in need.scope_ids if s not in granted]
    if permissions or scopes:
        raise ApiError(
            DENIED,
            permission_request=Missing(
                app_id=call.app_id,
                app_revision=call.app_revision,
                policy_revision=entry.module.policy_revision,
                method=call.method,
                missing_permissions=permissions,
                missing_scope_ids=scopes,
            ),
        )
    return need


async def _send(pipe: Pipe, data: bytes) -> None:
    with pipe:
        await pipe.write(data)


class Gateway:
    def __init__(self, db: Database, link: Link | None, directory: AppDirectory):
        self.directory = directory
        self.db = db
        self.link = link
        self.contexts: dict[str, Context] = {}
        self.in_flight = 0

    def _live(self, handle: str, ctx: Context) -> bool:
        return (
            self.contexts.get(handle) is ctx
            and time.monotonic() < ctx.deadline
            and self.directory.current(ctx.app)
        )

    async def _recipient(self, user: int, session: bytes) -> None:
        # 新的响应交付不能沿用已经退出、替换或过期的会话。这里不重查 App 策略。
        if (await asyncio.to_thread(current_user, self.db, session)).id != user:
            raise ApiError(UNAUTHORIZED)

    async def forward(
        self,
        user: int,
        session: bytes,
        call: AppCall,
        attachment: Attachment | None = None,
    ) -> tuple[int, Object | Attachment]:
        if self.link is None:
            raise ApiError(UNAVAILABLE)
        if self.in_flight >= 32:
            raise ApiError(BUSY)
        self.in_flight += 1
        try:
            async with asyncio.timeout(30), AsyncExitStack() as stack:
                entry = await self.directory.lookup(
                    user, call.app_id, session, with_settings=True
                )
                need = _admit(entry, call)
                binding = entry.app.binding.id
                source = (
                    await stack.enter_async_context(offer(self.link, binding, "send"))
                    if attachment is not None
                    else None
                )
                sink = (
                    await stack.enter_async_context(
                        offer(self.link, binding, "receive")
                    )
                    if call.response_type == "binary"
                    else None
                )
                if source or sink:
                    # 建立管道会让出事件循环。交付前重新检查授权，不能换绑或跨账号。
                    current = await self.directory.lookup(
                        user, call.app_id, session, with_settings=True
                    )
                    if current.app is not entry.app:
                        raise ApiError(UNAVAILABLE)
                    entry = current
                    need = _admit(entry, call)
                if entry.subject is None:
                    raise ApiError(UNAVAILABLE)
                args: Object = {
                    "subject": str(entry.subject),
                    "method": call.method,
                    "input": call.arguments,
                }
                if entry.settings is not None:
                    args["settings"] = entry.settings
                if sink:
                    args["output_file"] = {"pipe_id": sink.pipe_id}
                writer = None
                if source and attachment:
                    args["input_file"] = {
                        "pipe_id": source.pipe_id,
                        **attachment.info.model_dump(),
                    }
                    writer = asyncio.create_task(_send(source, attachment.data))
                handle = None
                if "records.read" in need.permissions:
                    handle = secrets.token_urlsafe(32)
                    args["user_context"] = handle
                    self.contexts[handle] = Context(
                        user,
                        session,
                        entry.app,
                        entry.module.policy_revision,
                        time.monotonic() + 10,
                    )
                try:
                    try:
                        reply = await self.link.call(
                            binding,
                            "call",
                            args,
                            target=("eupho.app", call.app_id, APP_VERSION),
                        )
                    finally:
                        if handle is not None:
                            self.contexts.pop(handle, None)
                    if writer and "error" not in reply:
                        await writer
                finally:
                    if writer:
                        writer.cancel()
                        await asyncio.gather(writer, return_exceptions=True)
                try:
                    validate_json(reply)
                    encoded = _encoded_body(reply)
                    private = [str(entry.subject), *self.contexts]
                    if handle:
                        private.append(handle)
                    if any(k.encode() in encoded for k in private):
                        raise ValueError("internal handle")
                    result: Object | Attachment = {}
                    failure = None
                    if set(reply) == {"error"}:
                        failure = AppFailure.model_validate(reply["error"])
                    elif type(reply.get("status")) is not int:
                        raise ValueError("missing status")
                    elif sink:
                        if set(reply) != {"status", "file"} or reply["status"] != 200:
                            raise ValueError("expected binary result")
                        info = FileInfo.model_validate(reply["file"])
                        data = await receive(sink, info.size, info.sha256)
                        if any(k.encode() in data for k in private):
                            raise ValueError("internal handle")
                        result = Attachment(info, data)
                    elif (
                        set(reply) == {"status", "body"}
                        and reply["status"] in (200, 202)
                        and isinstance(reply["body"], dict)
                    ):
                        result = cast(Object, reply["body"])
                    else:
                        raise ValueError("expected JSON object")
                except ValueError, RecursionError:
                    raise ApiError(BAD_RESULT) from None
                await self._recipient(user, session)
                if not self.directory.current(entry.app):
                    raise ApiError(UNAVAILABLE)
                if failure is not None:
                    raise ApiError(APP_ERROR, app_error=failure)
                return reply["status"], result
        except Rejected as exc:
            raise ApiError(_ERRORS.get(exc.kind, UNAVAILABLE)) from None
        except TimeoutError:
            raise ApiError(TIMEOUT) from None
        except RpcError, OSError, ValueError:
            raise ApiError(UNAVAILABLE) from None
        finally:
            self.in_flight -= 1

    async def _authorize(self, handle: str, ctx: Context, instance: str) -> None:
        try:
            entry = await self.directory.lookup(
                ctx.user, ctx.app.binding.provider, ctx.session
            )
        except ApiError:
            raise Rejected("permission-denied") from None
        if (
            entry.app is not ctx.app
            or not entry.module.enabled
            or entry.module.policy_revision != ctx.policy
            or "records.read" not in entry.module.granted_permissions
            or not self._live(handle, ctx)
            or ctx.instance not in (None, instance)
        ):
            raise Rejected("permission-denied")
        # 首次受保护调用锁定 Tenon 注入的真实实例。检查与写入间不得让出事件循环。
        ctx.instance = instance

    async def callback(self, params: Object) -> Object:
        if (
            params.get("service") != "eupho.context"
            or params.get("version") != "3.0"
            or not isinstance(params.get("arguments"), dict)
            or not isinstance(params.get("caller"), dict)
        ):
            raise Rejected("permission-denied")
        args, caller, method = (
            params["arguments"],
            params["caller"],
            params.get("method"),
        )
        handle = args.get("user_context")
        instance = caller.get("instance")
        if not isinstance(handle, str) or not isinstance(instance, str) or not instance:
            raise Rejected("permission-denied")
        ctx = self.contexts.get(handle)
        if (
            ctx is None
            or caller.get("module") != ctx.app.binding.provider
            or ctx.instance not in (None, instance)
            or not self._live(handle, ctx)
            or method != "read_records"
            or set(args) != {"user_context", "filter"}
        ):
            # 3.0 无 UI 槽位，不能从方法名推断受保护任务的范围。
            raise Rejected("permission-denied")
        if type(args["filter"]) is not dict:
            raise Rejected("invalid-input")
        try:
            query = RecordQuery.model_validate(args["filter"])
        except ValueError, ApiError:
            raise Rejected("invalid-input") from None
        await self._authorize(handle, ctx, instance)
        try:
            result = await asyncio.to_thread(read_record_page, self.db, ctx.user, query)
        except ApiError:
            raise Rejected("invalid-input") from None
        try:
            await self._recipient(ctx.user, ctx.session)
        except ApiError:
            raise Rejected("permission-denied") from None
        if not self._live(handle, ctx):
            raise Rejected("permission-denied")
        return result
