"""Core 应用网关：一次 HTTP 意图只交给当前安装的指定服务和实例。"""

import asyncio
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import cast

from pydantic import TypeAdapter

from app_catalog import DENIED, STALE_POLICY, UNAVAILABLE, Installation, lookup
from app_models import AppCall, Missing, Needs, Object, Permission
from app_ui import validate_output
from common import Identifier
from database import Database
from errors import NOT_FOUND, VALIDATION_ERROR, ApiError, ErrorDefinition
from record_models import RecordQuery
from record_storage import list_records
from tenon_rpc import Link, Rejected, encode

NOT_EXPORTED = ErrorDefinition("method-not-exported", "目标应用未导出该服务方法", 404)
CONFLICT = ErrorDefinition("revision-conflict", "应用内容已改变，请重新加载", 409)
REUSE = ErrorDefinition("request-conflict", "应用请求标识已用于其他参数", 409)
TIMEOUT = ErrorDefinition("deadline-exceeded", "应用请求超时，结果未确认", 504)
BUSY = ErrorDefinition("overloaded", "应用调用繁忙", 429)
BAD_RESULT = ErrorDefinition("invalid-app-result", "应用未返回可确认的结果", 502)
_ERRORS = {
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
    need: Needs
    deadline: float
    instance: str | None = None

    @property
    def target(self) -> tuple[str, str, str]:
        return self.call.service, self.call.app_id, self.call.version


def _admit(
    db: Database, user: int, session: bytes, call: AppCall
) -> tuple[Installation, Needs]:
    entry = lookup(db, user, call.installation_id, session)
    definition = entry.definition
    if definition.role != "app" or definition.id != call.app_id:
        raise ApiError(NOT_FOUND)
    entry.require(call.app_revision)
    for export in definition.exports or []:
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
            p for p in need.permissions if p not in entry.permissions
        ]
        scopes = [s for s in need.scope_ids if s not in entry.scopes]
        if permissions or scopes:
            hint = Missing(
                app_id=call.app_id,
                installation_id=call.installation_id,
                app_revision=call.app_revision,
                policy_revision=entry.policy_revision,
                service=call.service,
                method=call.method,
                missing_permissions=permissions,
                missing_scope_ids=scopes,
            )
            raise ApiError(DENIED, permission_request=hint)
        return entry, need
    raise ApiError(NOT_EXPORTED)


class Gateway:
    def __init__(self, db: Database, link: Link | None):
        self.db = db
        self.link = link
        self.contexts: dict[str, Context] = {}

    def _live(self, handle: str, ctx: Context) -> bool:
        return (
            self.contexts.get(handle) is ctx
            and time.monotonic() < ctx.deadline
            and self.link is not None
            and self.link.select(*ctx.target) == ctx.binding
        )

    async def forward(
        self, user: int, session: bytes, call: AppCall
    ) -> tuple[int, Object]:
        entry, need = await asyncio.to_thread(_admit, self.db, user, session, call)
        if self.link is None:
            raise ApiError(UNAVAILABLE)
        binding = self.link.select(call.service, call.app_id, call.version)
        if binding is None:
            raise ApiError(UNAVAILABLE)
        if len(self.contexts) >= 32:
            raise ApiError(BUSY)
        handle = secrets.token_urlsafe(32)
        ctx = Context(
            user,
            session,
            call,
            entry.policy_revision,
            binding,
            need,
            time.monotonic() + 10,
        )
        self.contexts[handle] = ctx
        try:
            # 先只发送随机句柄，直到目标以本次交付的证明完成反向解析才交付业务输入。
            reply = await self.link.call(
                binding, call.method, {"user_context": handle}, target=ctx.target
            )
            if not self._live(handle, ctx) or ctx.instance is None:
                raise ApiError(UNAVAILABLE)
            current = await asyncio.to_thread(
                lookup, self.db, user, call.installation_id, session
            )
            current.require(call.app_revision)
            if current.policy_revision != ctx.policy or not self._live(handle, ctx):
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
                if handle.encode() in encode(body):
                    raise ApiError(BAD_RESULT)
            except ValueError, RecursionError:
                raise ApiError(BAD_RESULT) from None
            return reply["status"], body
        except Rejected as exc:
            raise ApiError(_ERRORS.get(exc.kind, UNAVAILABLE)) from None
        finally:
            self.contexts.pop(handle, None)

    async def resolve(self, params: Object) -> Object:
        if params.get("service") != "ear.context" or params.get("version") != "1.0":
            raise Rejected("permission-denied")
        args = params["arguments"]
        handle = args.get("user_context")
        ctx = self.contexts.get(handle) if isinstance(handle, str) else None
        caller = params["caller"]
        if (
            not ctx
            or caller["module"] != ctx.call.app_id
            or not caller["instance"]
            or not self._live(handle, ctx)
        ):
            raise Rejected("permission-denied")
        try:
            entry = await asyncio.to_thread(
                lookup, self.db, ctx.user, ctx.call.installation_id, ctx.session
            )
            entry.require(ctx.call.app_revision)
        except ApiError:
            raise Rejected("permission-denied") from None
        if (
            entry.policy_revision != ctx.policy
            or entry.subject is None
            or not self._live(handle, ctx)
        ):
            raise Rejected("permission-denied")
        if params["method"] == "resolve":
            if (
                ctx.instance is not None
                or set(args) != {"user_context", "proof"}
                or not entry.proof
                or not isinstance(args["proof"], str)
                or not hmac.compare_digest(
                    entry.proof, hashlib.sha256(args["proof"].encode()).digest()
                )
            ):
                raise Rejected("permission-denied")
            ctx.instance = caller["instance"]
            return {
                "subject": str(entry.subject),
                "installation_id": str(entry.installation_id),
                "input": ctx.call.arguments,
            }
        if (
            params["method"] != "read_records"
            or ctx.instance != caller["instance"]
            or set(args) != {"user_context", "filter"}
            or "records.read" not in ctx.need.permissions
            or "records.read" not in entry.permissions
        ):
            raise Rejected("permission-denied")
        query = RecordQuery.model_validate(args["filter"])
        if query.limit > 20:
            raise Rejected("invalid-input")
        try:
            records = await asyncio.to_thread(list_records, self.db, ctx.user, query)
        except ApiError:
            raise Rejected("invalid-input") from None
        if not self._live(handle, ctx):
            raise Rejected("permission-denied")
        result = records.model_dump(
            mode="json", exclude={"items": {"__all__": {"user_id"}}}
        )
        if len(encode(result)) > 768 * 1024:
            raise Rejected("input-too-large")
        return result
