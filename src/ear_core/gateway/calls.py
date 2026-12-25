"""Core 应用网关：一次 HTTP 意图只交给当前获准的 ear.app 绑定。"""

import asyncio
import json
import secrets
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as midnight
from typing import cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import TypeAdapter

from src.tenon_rpc import LIMIT, Link, Rejected

from ..common import Identifier
from ..database import Database
from ..http.errors import NOT_FOUND, VALIDATION_ERROR, ApiError, ErrorDefinition
from ..modules.access import DENIED, STALE_POLICY, UNAVAILABLE
from ..modules.catalog import AppDirectory, Entry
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
    user: int
    session: bytes = field(repr=False)
    call: AppCall = field(repr=False)
    policy: str
    binding: str
    generation: UUID
    need: Needs
    deadline: float
    instance: str | None = None
    delegated: bool = False

    @property
    def target(self) -> tuple[str, str, str]:
        return "ear.app", self.call.app_id, "1.0"


def _admit(entry: Entry, call: AppCall) -> Needs:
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
        return need
    raise ApiError(NOT_EXPORTED)


@dataclass(frozen=True)
class Permit:
    # 只在原模块实例与会话有效时延续这一项任务，既不是登录凭据也不是任务队列。
    context: Context
    task_id: str
    start: str
    end: str


def _check_window(page: Object, ctx: Context, query: RecordQuery) -> None:
    # 只解释该绑定已校验的 dated_list 语义，不假设日期参数名。
    mapping = page["calls"]["generate"]["arguments"]
    values = {origin: ctx.call.arguments[key] for key, origin in mapping.items()}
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

    def _live(self, handle: str, ctx: Context) -> bool:
        return (
            (
                self.contexts.get(handle) is ctx
                or (handle in self.permits and self.permits[handle].context is ctx)
            )
            and time.monotonic() < ctx.deadline
            and self.link is not None
            and self.directory.active(
                ctx.call.app_id, ctx.call.app_revision, ctx.binding, ctx.generation
            )
            and self.link.select(*ctx.target) == ctx.binding
        )

    async def forward(
        self, user: int, session: bytes, call: AppCall
    ) -> tuple[int, Object]:
        entry = await self.directory.lookup(user, call.app_id, session)
        need = _admit(entry, call)
        if self.link is None:
            raise ApiError(UNAVAILABLE)
        binding = entry.app.binding.id
        if len(self.contexts) >= 32:
            raise ApiError(BUSY)
        handle = secrets.token_urlsafe(32)
        ctx = Context(
            user,
            session,
            call,
            entry.module.policy_revision,
            binding,
            entry.app.generation,
            need,
            time.monotonic() + 10,
        )
        self.contexts[handle] = ctx
        try:
            # 逻辑方法不是 Tenon 服务路由。只有反向核实调用者后才交付输入。
            reply = await self.link.call(
                binding, "call", {"user_context": handle}, target=ctx.target
            )
            if not self._live(handle, ctx) or ctx.instance is None:
                raise ApiError(UNAVAILABLE)
            current = await self.directory.lookup(user, call.app_id, session)
            current.require(call.app_revision)
            if current.module.policy_revision != ctx.policy or not self._live(
                handle, ctx
            ):
                raise ApiError(STALE_POLICY)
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
                if any(
                    k.encode() in encoded for k in (*self.contexts, *self.permits)
                ) or (entry.subject and str(entry.subject).encode() in encoded):
                    raise ApiError(BAD_RESULT)
            except ValueError, RecursionError:
                raise ApiError(BAD_RESULT) from None
            return reply["status"], body
        except Rejected as exc:
            raise ApiError(_ERRORS.get(exc.kind, UNAVAILABLE)) from None
        finally:
            self.contexts.pop(handle, None)

    async def _authorized(self, handle: str, ctx: Context) -> Entry:
        try:
            entry = await self.directory.lookup(ctx.user, ctx.call.app_id, ctx.session)
            entry.require(ctx.call.app_revision)
        except ApiError:
            raise Rejected("permission-denied") from None
        if (
            entry.module.policy_revision != ctx.policy
            or entry.subject is None
            or not self._live(handle, ctx)
        ):
            raise Rejected("permission-denied")
        return entry

    async def resolve(self, params: Object) -> Object:
        if (
            params.get("service") != "ear.context"
            or params.get("version") != "2.0"
            or not isinstance(params.get("arguments"), dict)
            or not isinstance(params.get("caller"), dict)
        ):
            raise Rejected("permission-denied")
        args = params["arguments"]
        handle = args.get("user_context")
        permit = self.permits.get(handle) if isinstance(handle, str) else None
        ctx = (
            permit.context
            if permit
            else self.contexts.get(handle)
            if isinstance(handle, str)
            else None
        )
        caller = params["caller"]
        if (
            not ctx
            or caller.get("module") != ctx.call.app_id
            or not isinstance(caller.get("instance"), str)
            or not caller["instance"]
            or not self._live(handle, ctx)
        ):
            raise Rejected("permission-denied")
        if (
            permit
            and params["method"] == "release_task"
            and ctx.instance == caller["instance"]
            and set(args) == {"user_context", "task_id"}
            and args["task_id"] == permit.task_id
        ):
            self.permits.pop(handle)
            return {}
        entry = await self._authorized(handle, ctx)
        if permit:
            if (
                ctx.instance != caller["instance"]
                or args.get("task_id") != permit.task_id
            ):
                raise Rejected("permission-denied")
            if params["method"] == "end_task" and set(args) == {
                "user_context",
                "task_id",
            }:
                # 一次性最终准入，业务结果及修订由 App 自己原子提交。
                self.permits.pop(handle)
                return {"accepted": True}
            if params["method"] != "read_records":
                raise Rejected("permission-denied")
        if params["method"] == "begin_task":
            if (
                ctx.delegated
                or ctx.instance != caller["instance"]
                or set(args) != {"user_context", "task_id", "start", "end"}
                or "records.read" not in ctx.need.permissions
                or "records.read" not in entry.module.granted_permissions
                or not any(
                    e.service == ctx.call.service
                    and e.version == ctx.call.version
                    and e.slots.get(ctx.call.method) == "generate"
                    for e in entry.module.exports
                )
            ):
                raise Rejected("permission-denied")
            window = RecordQuery.model_validate(
                {"start": args["start"], "end": args["end"]}
            )
            try:
                await asyncio.to_thread(
                    _check_window, entry.app.description.pages["default"], ctx, window
                )
                await self._authorized(handle, ctx)
            except (
                ValueError,
                TypeError,
                KeyError,
                OverflowError,
                ZoneInfoNotFoundError,
                ApiError,
            ):
                raise Rejected("invalid-input") from None
            if ctx.delegated or not self._live(handle, ctx):
                raise Rejected("permission-denied")
            task_id = str(_REQUEST.validate_python(args["task_id"]))
            if len(self.permits) >= 64:
                raise Rejected("overloaded")
            ctx.delegated = True
            token = secrets.token_urlsafe(32)
            lease = replace(
                ctx,
                deadline=time.monotonic() + 120,
                call=ctx.call.model_copy(update={"arguments": {}}),
            )
            self.permits[token] = Permit(lease, task_id, args["start"], args["end"])
            asyncio.get_running_loop().call_later(120, self.permits.pop, token, None)
            return {"task_context": token}
        if params["method"] == "resolve":
            if ctx.instance is not None or set(args) != {"user_context"}:
                raise Rejected("permission-denied")
            ctx.instance = caller["instance"]
            return {
                "subject": str(entry.subject),
                "input": ctx.call.arguments,
                "service": ctx.call.service,
                "version": ctx.call.version,
                "method": ctx.call.method,
            }
        if (
            params["method"] != "read_records"
            or ctx.instance != caller["instance"]
            or set(args)
            != (
                {"user_context", "task_id", "filter"}
                if permit
                else {"user_context", "filter"}
            )
            or "records.read" not in ctx.need.permissions
            or "records.read" not in entry.module.granted_permissions
        ):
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
        try:
            records = await asyncio.to_thread(list_records, self.db, ctx.user, query)
        except ApiError:
            raise Rejected("invalid-input") from None
        await self._authorized(handle, ctx)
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
