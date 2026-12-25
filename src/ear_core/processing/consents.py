"""dev0-2 处理器授权候选。只在完成授权迁移的独立测试实例装配。"""

import asyncio
import hmac
import json
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID, uuid7

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..auth import ActiveDatabase, CurrentUser
from ..database import Database
from ..http.errors import (
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
    problem_responses,
)
from ..modules.catalog import STALE_POLICY
from ..modules.models import ModuleName
from . import grants
from .capabilities import DescribedProcessor, register_formats
from .declarations import InputRule, OutputRule
from .registry import RETIRED

UNAVAILABLE = ErrorDefinition("service-unavailable", "指定处理器暂不可用", 503)

# 只接受已通过描述、角色和格式事务核对的在线集合；不是任意已声明服务。
type Admitted = Callable[[], dict[str, DescribedProcessor]]
type Revision = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Grant(BaseModel):
    id: ModuleName
    role: Literal["processor"] = "processor"
    granted_inputs: list[InputRule]
    policy_revision: Revision


class Available(Grant):
    name: str
    version: str
    description: str | None
    inputs: list[InputRule]
    outputs: list[OutputRule]
    input_confirmation_required: bool


class Approval(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    base_policy_revision: Revision
    confirm_inputs: bool

    @field_validator("confirm_inputs")
    @classmethod
    def explicit(cls, value: bool) -> bool:
        if not value:
            raise ValueError("必须明确批准当前声明")
        return value


class Directory(BaseModel):
    modules: list[Available]


class MyGrants(BaseModel):
    grants: list[Grant]


def check_on_loop(check: Callable[[], bool]) -> Callable[[], bool]:
    """由事件循环建立，在数据库线程调用。锁等待后不能使用之前缓存的绑定。"""
    loop = asyncio.get_running_loop()

    async def evaluate() -> bool:
        return check()

    def current() -> bool:
        return asyncio.run_coroutine_threadsafe(evaluate(), loop).result(timeout=5)

    return current


def consent_revision(
    db: Database,
    user: int,
    name: str,
    saved: UUID | None,
    candidate: DescribedProcessor | None = None,
) -> str:
    # 授权操作必须绑定已展示的能力和实例；撤销则不以在线或某个绑定为条件。
    body: list[object] = [
        "processor-consent-v1",
        str(db.instance_id),
        user,
        name,
        str(saved),
    ]
    if candidate is not None:
        body.extend(
            [
                candidate.binding.id,
                str(candidate.generation),
                candidate.binding.provider_version,
                candidate.description.model_dump(mode="json"),
            ]
        )
    return hmac.digest(
        db.cursor_key,
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode(),
        "sha256",
    ).hex()


def _rows(db: Database, user: int) -> dict[str, tuple[UUID, set[grants.Atom]]]:
    with db.connect() as conn:
        return {
            row["processor"]: (
                row["policy_revision"],
                grants.decode(row["approved_inputs"]) if row["enabled"] else set(),
            )
            for row in conn.execute(
                "SELECT processor,enabled,policy_revision,approved_inputs FROM processor_access WHERE user_id=%s",
                (user,),
            )
        }


def _available(
    db: Database,
    user: int,
    candidate: DescribedProcessor,
    saved: UUID | None,
    scope: set[grants.Atom],
) -> Available:
    binding = candidate.binding
    spec = candidate.description.spec
    if not binding.provider_version:
        raise ApiError(UNAVAILABLE)
    return Available(
        id=binding.provider,
        name=binding.provider_name or binding.provider,
        version=binding.provider_version,
        description=binding.provider_description,
        inputs=spec.inputs,
        outputs=spec.outputs,
        granted_inputs=grants.describe(grants.intersect(scope, grants.atoms(spec))),
        input_confirmation_required=grants.needs_confirmation(scope, spec),
        policy_revision=consent_revision(db, user, binding.provider, saved, candidate),
    )


def admit_processor(
    db: Database, candidate: DescribedProcessor, current: Callable[[], bool]
) -> None:
    """将经过结构检查的新绑定送入业务目录之前，原子核对格式并收窄旧授权。"""
    name = candidate.binding.provider
    if (
        not candidate.binding.provider_version
        or name in RETIRED
        or name == "ear.core.main"
    ):
        raise ValueError("invalid processor identity")
    with db.connect() as conn:
        # 不能让一个格式或历史授权上的锁无限占用探测名额。
        conn.execute("SET LOCAL lock_timeout = '1500ms'")
        conn.execute("SET LOCAL statement_timeout = '5s'")
        # 首次批准时还没有可供 FOR UPDATE 的行。与该模块的所有批准事务互斥，
        # 避免新版收窄范围时漏掉正在提交的第一份授权；锁键碰撞只会多等待。
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('ear.processor'), hashtext(%s))",
            (name,),
        )
        # v4 历史应用不能由同名处理器接管。尚无部署记录的新服务不需要安装 UUID。
        prior = conn.execute(
            "SELECT definition->>'role' AS role FROM module_installations WHERE id=%s",
            (name,),
        ).fetchone()
        if prior and prior["role"] != "processor":
            raise ValueError("conflicting module role")
        register_formats(conn, candidate.description)
        declared = grants.atoms(candidate.description.spec)
        for row in conn.execute(
            """SELECT user_id,approved_inputs FROM processor_access
            WHERE processor=%s AND enabled ORDER BY user_id FOR UPDATE""",
            (name,),
        ):
            original = grants.decode(row["approved_inputs"])
            remaining = grants.intersect(original, declared)
            if original != remaining:
                conn.execute(
                    """UPDATE processor_access SET enabled=%s,approved_inputs=%s,policy_revision=%s
                    WHERE user_id=%s AND processor=%s""",
                    (
                        bool(remaining),
                        grants.encode(remaining),
                        uuid7(),
                        row["user_id"],
                        name,
                    ),
                )
        if not current():
            raise ApiError(STALE_POLICY)


def _change(
    db: Database,
    user: int,
    name: str,
    revision: str,
    candidate: DescribedProcessor | None,
    current: Callable[[], bool] | None = None,
) -> Available | None:
    with db.connect() as conn:
        if candidate is not None:
            # 共享锁允许不同账号同时操作，离线撤销不依赖新服务的准入。
            conn.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtext('ear.processor'), hashtext(%s))",
                (name,),
            )
        # 首次授权没有可锁行。按账号串行化但不阻塞结果外键的 KEY SHARE，
        # 否则持有策略锁的发布事务与等待策略锁的撤权事务会互相等待。
        if not conn.execute(
            "SELECT id FROM users WHERE id=%s FOR NO KEY UPDATE", (user,)
        ).fetchone():
            raise ApiError(NOT_FOUND)
        key = (user, name)
        row = conn.execute(
            "SELECT enabled,policy_revision,approved_inputs FROM processor_access WHERE user_id=%s AND processor=%s FOR UPDATE",
            key,
        ).fetchone()
        if candidate is None and (not row or not row["enabled"]):
            raise ApiError(NOT_FOUND)
        expected = consent_revision(
            db, user, name, row["policy_revision"] if row else None, candidate
        )
        if not hmac.compare_digest(expected, revision):
            raise ApiError(STALE_POLICY)
        updated = uuid7()
        if candidate is None:
            conn.execute(
                "UPDATE processor_access SET enabled=false,approved_inputs='{}',policy_revision=%s WHERE user_id=%s AND processor=%s",
                (updated, *key),
            )
            conn.execute(
                """UPDATE processing_tasks SET status='cancelled',claim_id=NULL,lease_until=NULL,updated_at=clock_timestamp()
                            WHERE user_id=%s AND processor=%s AND status IN ('queued','running')""",
                key,
            )
            return None
        if candidate.binding.provider != name or current is None or not current():
            raise ApiError(UNAVAILABLE)
        scope = grants.atoms(candidate.description.spec)
        if row and row["enabled"] and grants.decode(row["approved_inputs"]) == scope:
            return _available(db, user, candidate, row["policy_revision"], scope)
        conn.execute(
            """INSERT INTO processor_access (user_id,processor,enabled,policy_revision,approved_inputs)
            VALUES (%s,%s,true,%s,%s) ON CONFLICT (user_id,processor) DO UPDATE SET enabled=true,
            policy_revision=excluded.policy_revision, approved_inputs=excluded.approved_inputs""",
            (*key, updated, grants.encode(scope)),
        )
        result = _available(db, user, candidate, updated, scope)
        if not current():
            raise ApiError(STALE_POLICY)
        return result


def consent_router(admitted: Admitted) -> APIRouter:
    router = APIRouter(responses=problem_responses(UNAUTHORIZED, VALIDATION_ERROR))

    @router.get("/modules", response_model_exclude_none=True)
    async def modules(db: ActiveDatabase, user: CurrentUser) -> Directory:
        # 读取授权期间可能换绑。不能把上一版范围与读取途中才完成准入的新描述组合。
        before = admitted()
        rows = await asyncio.to_thread(_rows, db, user.id)
        items = admitted()
        return Directory(
            modules=[
                _available(
                    db,
                    user.id,
                    items[name],
                    *rows.get(name, (None, set[grants.Atom]())),
                )
                for name in sorted(items)
                if before.get(name) == items[name]
            ]
        )

    @router.get("/users/me/module-grants", response_model_exclude_none=True)
    async def mine(db: ActiveDatabase, user: CurrentUser) -> MyGrants:
        rows = await asyncio.to_thread(_rows, db, user.id)
        return MyGrants(
            grants=[
                Grant(
                    id=name,
                    granted_inputs=grants.describe(scope),
                    policy_revision=consent_revision(db, user.id, name, saved),
                )
                for name, (saved, scope) in sorted(rows.items())
                if scope
            ]
        )

    @router.put(
        "/modules/{module_id}/access",
        response_model_exclude_none=True,
        responses=problem_responses(UNAVAILABLE, STALE_POLICY),
    )
    async def approve(
        module_id: ModuleName, change: Approval, db: ActiveDatabase, user: CurrentUser
    ) -> Available:
        candidate = admitted().get(module_id)
        if candidate is None:
            raise ApiError(UNAVAILABLE)
        current = check_on_loop(lambda: admitted().get(module_id) == candidate)
        result = await asyncio.to_thread(
            _change,
            db,
            user.id,
            module_id,
            change.base_policy_revision,
            candidate,
            current,
        )
        assert result is not None
        return result

    @router.delete(
        "/users/me/module-grants/{module_id}",
        status_code=204,
        responses=problem_responses(NOT_FOUND, STALE_POLICY),
    )
    async def revoke(
        module_id: ModuleName,
        db: ActiveDatabase,
        user: CurrentUser,
        base_policy_revision: Annotated[Revision, Query()],
    ) -> Response:
        await asyncio.to_thread(
            _change, db, user.id, module_id, base_policy_revision, None
        )
        return Response(status_code=204)

    return router
