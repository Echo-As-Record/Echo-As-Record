"""Core 应用网关：一次 HTTP 意图只交给当前获准的 eupho.app 绑定。"""

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as midnight
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import TypeAdapter

from src.tenon_rpc import LIMIT, Link, Rejected

from ..auth import current_user
from ..common import Identifier
from ..database import Database
from ..http.errors import (
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
)
from ..modules.access import DENIED, UNAVAILABLE
from ..modules.catalog import APP_VERSION, AppDirectory, Entry
from ..modules.description import Application
from ..modules.models import AppCall, Missing, Needs, Object, Permission
from ..records.models import RecordQuery
from ..records.storage import list_records
from .ui import validate_output


def _encoded_body(body: Object) -> bytes:
    # 网关预检的是业务对象而非完整的 RPC 帧。沿用原有的大小预算和敏感句柄检查。
    data = (
        json.dumps(
            {"jsonrpc": "2.0", **body},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )
    if len(data) > LIMIT:
        raise ValueError("oversized RPC body")
    return data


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
_REQUEST = TypeAdapter(Identifier)


@dataclass
class Context:
    """仅需读取记录的方法创建。临时资格不等于账号身份。"""

    user: int
    session: bytes = field(repr=False)
    app: Application = field(repr=False)
    policy: str
    deadline: float
    # 仅 generate 可再委派一次；普通读取无需保留业务参数。
    window_args: Object | None = field(default=None, repr=False)
    instance: str | None = None


def _admit(entry: Entry, call: AppCall) -> tuple[str, Needs]:
    entry.require(call.app_revision)
    for export in entry.module.exports:
        if (export.service, export.version) != (
            call.service,
            call.version,
        ) or call.method not in export.methods:
            continue
        slot = export.slots[call.method]
        write = slot not in ("index", "load")
        if write != ("request_id" in call.arguments):
            raise ApiError(VALIDATION_ERROR)
        if write:
            try:
                _REQUEST.validate_python(call.arguments["request_id"])
            except ValueError:
                raise ApiError(VALIDATION_ERROR) from None
        need = export.needs.get(call.method, Needs())
        permissions: list[Permission] = [
            p for p in need.permissions if p not in entry.module.granted_permissions
        ]
        granted = {scope.id for scope in entry.module.granted_scopes}
        scopes = [s for s in need.scope_ids if s not in granted]
        if permissions or scopes:
            hint = Missing(
                app_id=call.app_id,
                app_revision=call.app_revision,
                policy_revision=entry.module.policy_revision,
                service=call.service,
                method=call.method,
                missing_permissions=permissions,
                missing_scope_ids=scopes,
            )
            raise ApiError(DENIED, permission_request=hint)
        return slot, need
    raise ApiError(NOT_EXPORTED)


@dataclass(frozen=True)
class Permit:
    # 只在原模块实例与会话有效时延续这一项任务，既不是登录凭据也不是任务队列。
    context: Context
    task_id: str
    start: str
    end: str


def _check_window(page: Object, arguments: Object, query: RecordQuery) -> None:
    # 只解释该绑定已校验的 dated_list 语义，不假设日期参数名。
    mapping = page["calls"]["generate"]["arguments"]
    values = {origin: arguments[key] for key, origin in mapping.items()}
    stamp = date.fromisoformat(values["view.date"])
    zone = ZoneInfo(values["view.timezone"])
    start = datetime.combine(stamp, midnight.min, zone).astimezone(UTC)
    end = datetime.combine(stamp + timedelta(days=1), midnight.min, zone).astimezone(
        UTC
    )
    if query.start != start or query.end != end or start >= end:
        raise ValueError


class Gateway:
    def __init__(self, db: Database, link: Link | None, directory: AppDirectory):
        self.directory = directory
        self.db = db
        self.link = link
        self.contexts: dict[str, Context] = {}
        self.permits: dict[str, Permit] = {}
        self.in_flight = 0

    def _live(self, handle: str, ctx: Context) -> bool:
        permit = self.permits.get(handle)
        return (
            (
                self.contexts.get(handle) is ctx
                or (permit is not None and permit.context is ctx)
            )
            and time.monotonic() < ctx.deadline
            and self.directory.current(ctx.app)
        )

    async def _recipient(self, user: int, session: bytes) -> None:
        # 新的响应交付不能沿用已经退出、替换或过期的会话。这里不重查 App 策略。
        if (await asyncio.to_thread(current_user, self.db, session)).id != user:
            raise ApiError(UNAUTHORIZED)

    async def forward(
        self, user: int, session: bytes, call: AppCall
    ) -> tuple[int, Object]:
        entry = await self.directory.lookup(
            user, call.app_id, session, with_settings=True
        )
        slot, need = _admit(entry, call)
        if self.link is None or entry.subject is None:
            raise ApiError(UNAVAILABLE)
        if self.in_flight >= 32:
            raise ApiError(BUSY)
        # 宿主固定接收实例；身份与受控能力均由 Core 注入，不从业务 input 提取。
        args: Object = {
            "subject": str(entry.subject),
            "service": call.service,
            "version": call.version,
            "method": call.method,
            "input": call.arguments,
        }
        if entry.settings is not None:
            args["settings"] = entry.settings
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
                call.arguments if slot == "generate" else None,
            )
        self.in_flight += 1
        try:
            try:
                reply = await self.link.call(
                    entry.app.binding.id,
                    "call",
                    args,
                    target=("eupho.app", call.app_id, APP_VERSION),
                )
            finally:
                # RPC 已结束，不能在 HTTP 响应检查期间继续申请新能力。
                if handle is not None:
                    self.contexts.pop(handle, None)
            # 只核对接收响应的会话和运行代，不以事后授权变更否定已准入操作。
            await self._recipient(user, session)
            if not self.directory.current(entry.app):
                raise ApiError(UNAVAILABLE)
            if (
                set(reply) != {"status", "body"}
                or type(reply["status"]) is not int
                or reply["status"] not in (200, 202)
                or not isinstance(reply["body"], dict)
            ):
                raise ApiError(BAD_RESULT)
            body = cast(Object, reply["body"])
            try:
                validate_output(body)
                encoded = _encoded_body(body)
                if (
                    str(entry.subject).encode() in encoded
                    or (handle is not None and handle.encode() in encoded)
                    or any(
                        k.encode() in encoded for k in (*self.contexts, *self.permits)
                    )
                ):
                    raise ApiError(BAD_RESULT)
            except ValueError, RecursionError:
                raise ApiError(BAD_RESULT) from None
            return reply["status"], body
        except Rejected as exc:
            raise ApiError(_ERRORS.get(exc.kind, UNAVAILABLE)) from None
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
        permit = self.permits.get(handle)
        ctx = permit.context if permit else self.contexts.get(handle)
        if (
            ctx is None
            or caller.get("module") != ctx.app.binding.provider
            or ctx.instance not in (None, instance)
            or not self._live(handle, ctx)
        ):
            raise Rejected("permission-denied")
        if permit:
            if args.get("task_id") != permit.task_id:
                raise Rejected("permission-denied")
            if method in ("release_task", "end_task") and set(args) == {
                "user_context",
                "task_id",
            }:
                # 释放不读数据，允许撤权后主动清理；最终准入则是独立的受保护操作。
                if method == "end_task":
                    await self._authorize(handle, ctx, instance)
                self.permits.pop(handle)
                return {"accepted": True} if method == "end_task" else {}
        if method == "begin_task":
            window_args = ctx.window_args
            if (
                permit
                or window_args is None
                or set(args) != {"user_context", "task_id", "start", "end"}
            ):
                raise Rejected("permission-denied")
            window = RecordQuery.model_validate(
                {"start": args["start"], "end": args["end"]}
            )
            try:
                await asyncio.to_thread(
                    _check_window,
                    ctx.app.description.pages["default"],
                    window_args,
                    window,
                )
            except (
                ValueError,
                TypeError,
                KeyError,
                OverflowError,
                ZoneInfoNotFoundError,
                ApiError,
            ):
                raise Rejected("invalid-input") from None
            task_id = str(_REQUEST.validate_python(args["task_id"]))
            await self._authorize(handle, ctx, instance)
            # 等待数据库或时区校验期间，另一请求可能已使用这次委派。
            if ctx.window_args is not window_args:
                raise Rejected("permission-denied")
            if len(self.permits) >= 64:
                raise Rejected("overloaded")
            ctx.window_args = None
            token = secrets.token_urlsafe(32)
            lease = replace(ctx, deadline=time.monotonic() + 120)
            self.permits[token] = Permit(lease, task_id, args["start"], args["end"])
            asyncio.get_running_loop().call_later(120, self.permits.pop, token, None)
            return {"task_context": token}
        keys = (
            {"user_context", "filter", "task_id"}
            if permit
            else {"user_context", "filter"}
        )
        if method != "read_records" or set(args) != keys:
            raise Rejected("permission-denied")
        if type(args["filter"]) is not dict:
            raise Rejected("invalid-input")
        if permit and (
            args["filter"].get("start") != permit.start
            or args["filter"].get("end") != permit.end
            or set(args["filter"]) - {"start", "end", "limit", "cursor", "order"}
        ):
            raise Rejected("permission-denied")
        query = RecordQuery.model_validate(args["filter"])
        if query.limit > 20:
            raise Rejected("invalid-input")
        await self._authorize(handle, ctx, instance)
        try:
            records = await asyncio.to_thread(list_records, self.db, ctx.user, query)
        except ApiError:
            raise Rejected("invalid-input") from None
        try:
            await self._recipient(ctx.user, ctx.session)
        except ApiError:
            raise Rejected("permission-denied") from None
        if not self._live(handle, ctx):
            raise Rejected("permission-denied")
        result = records.model_dump(
            mode="json", exclude={"items": {"__all__": {"user_id"}}}
        )
        try:
            size = len(_encoded_body(result))
        except ValueError:
            raise Rejected("input-too-large") from None
        if size > 768 * 1024:
            raise Rejected("input-too-large")
        return result
