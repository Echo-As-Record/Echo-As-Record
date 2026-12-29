"""在线模块目录与本人授权分离。离线授权只允许撤销。"""

import asyncio
import hmac
import json
from collections.abc import Callable
from typing import Annotated, Literal
from uuid import UUID, uuid7

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..auth import ActiveDatabase, CurrentUser
from ..database import Database
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    NOT_FOUND,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
    problem_responses,
)
from ..http.json_body import strict_body
from ..modules import settings
from ..modules.access import DENIED, STALE_POLICY
from ..modules.catalog import AppDirectory
from ..modules.models import AccessChange, AppGrant, AppModule, ModuleName, Permission
from ..modules.permissions import PermissionDefinition, permission_definitions
from ..role_storage import ensure_role
from . import grants
from .capabilities import DescribedProcessor, register_formats
from .declarations import InputRule, OutputRule

UNAVAILABLE = ErrorDefinition("service-unavailable", "指定模块暂不可用", 503)

# 只接受已通过描述、角色和格式事务核对的在线集合；不是任意已声明服务。
type Admitted = Callable[[], dict[str, DescribedProcessor]]
type Revision = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class Grant(BaseModel):
    id: ModuleName
    role: Literal["processor"]
    granted_inputs: list[InputRule]
    policy_revision: Revision


class Available(Grant):
    has_settings: Literal[True] | None = Field(
        default=None, description="声明个人业务设置时为 true，否则省略"
    )
    name: str
    version: str
    description: str | None = None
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
    modules: list[Available | AppModule]
    permission_definitions: dict[Permission, PermissionDefinition] = Field(
        description="Core 提供的完整应用权限字典，按权限标识查找；不代表已授权"
    )


class MyGrants(BaseModel):
    grants: list[Grant | AppGrant]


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
        role="processor",
        has_settings=True if candidate.description.settings is not None else None,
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
    if not candidate.binding.provider_version or name == "eupho.core.main":
        raise ValueError("invalid processor identity")
    with db.connect() as conn:
        # 不能让一个格式或历史授权上的锁无限占用探测名额。
        conn.execute("SET LOCAL lock_timeout = '1500ms'")
        conn.execute("SET LOCAL statement_timeout = '5s'")
        # 首次批准时还没有可供 FOR UPDATE 的行。与该模块的所有批准事务互斥，
        # 避免新版收窄范围时漏掉正在提交的第一份授权；锁键碰撞只会多等待。
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('eupho.processor'), hashtext(%s))",
            (name,),
        )
        ensure_role(conn, name, "processor")
        settings.invalidate_changed(conn, name, candidate.description.settings)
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
                "SELECT pg_advisory_xact_lock_shared(hashtext('eupho.processor'), hashtext(%s))",
                (name,),
            )
        # 首次授权没有可锁行。按账号串行化但不阻塞结果外键的 KEY SHARE，
        # 避免与结果发布引用 users 的外键锁冲突。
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
            # 与领取按同一账号策略行串行。已领取的尝试按原范围完成，按主键顺序只取消排队项。
            conn.execute(
                """WITH pending AS MATERIALIZED (
                    SELECT user_id,id FROM processing_tasks WHERE user_id=%s AND processor=%s
                    AND status='queued' ORDER BY user_id,id FOR UPDATE)
                    UPDATE processing_tasks t SET status='cancelled',claim_id=NULL,lease_until=NULL,updated_at=clock_timestamp()
                    FROM pending WHERE t.user_id=pending.user_id AND t.id=pending.id""",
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


def _app_grant(db: Database, user: int, name: str) -> bool:
    with db.connect() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM app_access WHERE user_id=%s AND module_id=%s",
                (user, name),
            ).fetchone()
            is not None
        )


async def list_processors(
    db: Database, user: int, admitted: Admitted
) -> list[Available]:
    # 读取授权期间可能换绑。不能把上一版范围与读取途中才完成准入的新描述组合。
    before = admitted()
    rows = await asyncio.to_thread(_rows, db, user)
    items = admitted()
    return [
        _available(db, user, items[name], *rows.get(name, (None, set[grants.Atom]())))
        for name in sorted(items)
        if before.get(name) == items[name]
    ]


def consent_router(admitted: Admitted, apps: AppDirectory | None = None) -> APIRouter:
    router = APIRouter(
        tags=["模块与授权"], responses=problem_responses(UNAUTHORIZED, VALIDATION_ERROR)
    )

    @router.get(
        "/modules",
        summary="列出当前可用的处理器和应用",
        response_model_exclude_none=True,
    )
    async def modules(db: ActiveDatabase, user: CurrentUser) -> Directory:
        """只显示已通过业务准入的在线模块；可用不代表用户已授权。"""
        entries: list[Available | AppModule] = list(
            await list_processors(db, user.id, admitted)
        )
        if apps:
            entries.extend(await apps.available(user.id))
        return Directory(
            modules=sorted(entries, key=lambda item: item.id),
            permission_definitions=permission_definitions(),
        )

    @router.get(
        "/users/me/module-grants",
        summary="列出本人的模块授权",
        response_model_exclude_none=True,
    )
    async def mine(db: ActiveDatabase, user: CurrentUser) -> MyGrants:
        """列出当前仍保留的授权，含已离线模块；修订仅用于撤销。"""
        rows = await asyncio.to_thread(_rows, db, user.id)
        grants_list: list[Grant | AppGrant] = [
            Grant(
                id=name,
                role="processor",
                granted_inputs=grants.describe(scope),
                policy_revision=consent_revision(db, user.id, name, saved),
            )
            for name, (saved, scope) in sorted(rows.items())
            if scope
        ]
        if apps:
            grants_list.extend(await apps.grants(user.id))
        return MyGrants(grants=sorted(grants_list, key=lambda item: item.id))

    @router.put(
        "/users/me/module-grants/{module_id}",
        summary="批准当前模块的访问范围",
        response_model_exclude_none=True,
        responses=problem_responses(
            UNAVAILABLE,
            STALE_POLICY,
            DENIED,
            BAD_REQUEST,
            INVALID_JSON,
            CONTENT_TOO_LARGE,
            UNSUPPORTED_MEDIA_TYPE,
        ),
    )
    async def approve(
        module_id: ModuleName,
        change: Approval | AccessChange,
        request: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> Available | AppModule:
        """按在线项最新修订明确确认处理器输入或替换应用权限。"""
        await strict_body(request)
        if isinstance(change, AccessChange):
            if not apps or not apps.contains(module_id):
                raise ApiError(UNAVAILABLE)
            return await apps.approve(user.id, module_id, change)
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
        summary="撤销本人的模块授权",
        status_code=204,
        responses=problem_responses(NOT_FOUND, STALE_POLICY),
    )
    async def revoke(
        module_id: ModuleName,
        db: ActiveDatabase,
        user: CurrentUser,
        base_policy_revision: Annotated[Revision, Query()],
    ) -> Response:
        """使用我的授权中该项的修订，不要求模块在线，不删除历史或私有分区。处理器只取消排队项，已领取的尝试仍能完成并发布。"""
        # 按持久角色而非在线绑定选路，不能要求离线提供者响应。
        if apps and await asyncio.to_thread(_app_grant, db, user.id, module_id):
            await apps.revoke(user.id, module_id, base_policy_revision)
        else:
            await asyncio.to_thread(
                _change, db, user.id, module_id, base_policy_revision, None
            )
        return Response(status_code=204)

    def target(name: str) -> settings.Target:
        # 只接受业务目录已核验的当前绑定，不查询或创建授权行。
        candidate = admitted().get(name)
        if apps and apps.contains(name):
            if candidate is not None:
                raise ApiError(UNAVAILABLE)
            app = apps.settings_target(name)
            if app is None:
                raise ApiError(NOT_FOUND)
            return app
        if candidate is None or candidate.binding.provider != name:
            raise ApiError(UNAVAILABLE)
        schema = candidate.description.settings
        if schema is None:
            raise ApiError(NOT_FOUND)
        return settings.Target(name, "processor", candidate.generation, schema)

    async def configure(
        db: Database, user: int, name: str, change: settings.SettingsChange | None
    ) -> settings.PersonalSettings:
        shown = target(name)

        def current() -> bool:
            try:
                return target(name) == shown
            except ApiError:
                return False

        return await asyncio.to_thread(
            settings.personal_settings, db, user, shown, change, check_on_loop(current)
        )

    @router.get(
        "/users/me/module-settings/{module_id}",
        summary="读取本人对在线模块的业务设置",
        response_model_exclude_none=True,
        responses=problem_responses(UNAVAILABLE, NOT_FOUND, settings.CONFLICT),
    )
    async def get_settings(
        module_id: ModuleName, db: ActiveDatabase, user: CurrentUser
    ) -> settings.PersonalSettings:
        """仅本人。支持在启用或授权前读取；未保存或声明失效时返回当前默认值。"""
        return await configure(db, user.id, module_id, None)

    @router.put(
        "/users/me/module-settings/{module_id}",
        summary="全量替换本人的模块业务设置",
        response_model_exclude_none=True,
        responses=problem_responses(
            UNAVAILABLE,
            NOT_FOUND,
            settings.CONFLICT,
            BAD_REQUEST,
            INVALID_JSON,
            CONTENT_TOO_LARGE,
            UNSUPPORTED_MEDIA_TYPE,
        ),
    )
    async def put_settings(
        module_id: ModuleName,
        change: settings.SettingsChange,
        request: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> settings.PersonalSettings:
        """使用设置专用修订，不改变用户授权。冲突或超时请重读，已领取的任务和已交付的调用不变。"""
        await strict_body(request)
        return await configure(db, user.id, module_id, change)

    return router
