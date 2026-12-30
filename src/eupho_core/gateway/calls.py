"""Core 应用网关：一次 HTTP 意图只交给当前获准的 eupho.app 绑定。"""

import asyncio
import secrets
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import cast
from uuid import UUID

from tenon_sdk import Pipe, RpcError

from src.tenon_rpc import Link, Rejected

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
from ..processing.runtime import ProcessorRuntime
from .context import OPERATIONS, dispatch, encoded_body
from .payload import validate_json
from .raw_files import OpenRawData, PutRawData, transfer
from .transfer import Attachment, FileInfo, offer, receive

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
    """只绑定本次导出方法已获准的操作，不继承应用其他方法的权限。"""

    user: int
    session: bytes = field(repr=False)
    app: Application = field(repr=False)
    policy: str
    deadline: float
    permissions: frozenset[Permission]
    subject: UUID = field(repr=False)
    transfer: asyncio.Task[Object] | None = field(default=None, repr=False)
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
        self.runtime: ProcessorRuntime | None = None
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
                permissions = frozenset(need.permissions)
                if any(op.required <= permissions for op in OPERATIONS.values()):
                    handle = secrets.token_urlsafe(32)
                    args["user_context"] = handle
                    self.contexts[handle] = Context(
                        user,
                        session,
                        entry.app,
                        entry.module.policy_revision,
                        time.monotonic() + 10,
                        permissions,
                        entry.subject,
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
                            expired = self.contexts.pop(handle, None)
                            if expired and expired.transfer:
                                expired.transfer.cancel()
                                await asyncio.gather(
                                    expired.transfer, return_exceptions=True
                                )
                    if writer and "error" not in reply:
                        await writer
                finally:
                    if writer:
                        writer.cancel()
                        await asyncio.gather(writer, return_exceptions=True)
                try:
                    validate_json(reply)
                    encoded = encoded_body(reply)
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
            or not ctx.permissions.issubset(entry.module.granted_permissions)
            or not self._live(handle, ctx)
            or ctx.instance not in (None, instance)
        ):
            raise Rejected("permission-denied")
        # 首次受保护调用锁定 Tenon 注入的真实实例。检查与写入间不得让出事件循环。
        ctx.instance = instance

    async def callback(self, params: Object) -> Object:
        if (
            params.get("service") != "eupho.context"
            or params.get("version") not in ("3.0", "3.1", "3.2", "3.3")
            or not isinstance(params.get("method"), str)
            or not isinstance(params.get("arguments"), dict)
            or not isinstance(params.get("caller"), dict)
        ):
            raise Rejected("permission-denied")
        args, caller, method = (
            params["arguments"],
            params["caller"],
            params["method"],
        )
        handle = args.get("user_context")
        instance = caller.get("instance")
        if not isinstance(handle, str) or not isinstance(instance, str) or not instance:
            raise Rejected("permission-denied")
        ctx = self.contexts.get(handle)
        operation = OPERATIONS.get(method)
        if (
            ctx is None
            or caller.get("module") != ctx.app.binding.provider
            or ctx.instance not in (None, instance)
            or not self._live(handle, ctx)
            or operation is None
            or not operation.required <= ctx.permissions
        ):
            raise Rejected("permission-denied")

        async def recheck() -> None:
            await self._authorize(handle, ctx, instance)

        request = operation.validate(args, int(params["version"][2:]))
        await recheck()
        try:
            if isinstance(request, OpenRawData | PutRawData):
                if ctx.transfer:
                    raise Rejected("overloaded")
                job = asyncio.create_task(
                    transfer(
                        self.db,
                        ctx.user,
                        self.runtime,
                        request,
                        recheck,
                        link=self.link,
                        caller=caller,
                        version=params["version"],
                        subject=ctx.subject,
                        deadline=ctx.deadline,
                    )
                )
                ctx.transfer = job
                try:
                    result = await job
                finally:
                    ctx.transfer = None
            else:
                result = await dispatch(
                    self.db, ctx.user, self.runtime, method, request, recheck
                )
        except ApiError as exc:
            # 旧版记录回调只用 invalid-input；新方法保留 HTTP 业务错误短码。
            kind = "invalid-input" if method == "read_records" else exc.definition.name
            raise Rejected(kind) from None
        try:
            await self._recipient(ctx.user, ctx.session)
        except ApiError:
            raise Rejected("permission-denied") from None
        if not self._live(handle, ctx):
            raise Rejected("permission-denied")
        return result
