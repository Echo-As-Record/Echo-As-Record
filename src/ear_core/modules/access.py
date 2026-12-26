"""App 按账号和模块持久授权。准入收窄上限，撤销不改变私有分区。"""

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid7

from psycopg.rows import DictRow
from psycopg.types.json import Json

from ..database import Database
from ..http.errors import (
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
)
from ..processing.registry import RETIRED
from ..role_storage import ensure_role
from .description import Application
from .models import AccessChange, AppGrant, AppModule, Permission, Scope
from .settings import SettingsSchema, Values, invalidate_changed, snapshot

DISABLED = ErrorDefinition("module-disabled", "此账号尚未启用该模块", 403)
DENIED = ErrorDefinition("permission-denied", "当前账号未授予所需权限", 403)
STALE_POLICY = ErrorDefinition("policy-conflict", "授权设置已变化，请重新读取", 409)
STALE_APP = ErrorDefinition("app-revision-mismatch", "应用契约已变化，请重新加载", 409)
UNAVAILABLE = ErrorDefinition("service-unavailable", "指定应用服务暂不可用", 503)


@dataclass(frozen=True)
class Access:
    enabled: bool = False
    subject: UUID | None = None
    revision: UUID | None = None
    permissions: tuple[Permission, ...] = ()
    scopes: tuple[Scope, ...] = ()

    def retained(self) -> bool:
        return self.enabled or bool(self.permissions or self.scopes)

    def narrow(self, app: Application) -> Access:
        # 同一 ID、不同目标/用途/类别不是原范围。失去最后一项范围也失去外发能力。
        desc = app.description
        scopes = tuple(s for s in self.scopes if s in desc.egress_scopes)
        permissions: tuple[Permission, ...] = tuple(
            p
            for p in self.permissions
            if p in desc.requested_permissions and (p != "data.egress" or scopes)
        )
        return Access(self.enabled, self.subject, self.revision, permissions, scopes)

    def grant(
        self, db: Database, user: int, name: str, app: Application | None = None
    ) -> AppGrant:
        # 在线批准绑定本次准入代与能力；离线撤销不依赖当前运行实例。
        binding = f"{app.generation}:{app.revision}" if app else None
        context = (
            f"app-access-v1:{db.instance_id}:{user}:{name}:{self.revision}:{binding}"
        )
        return AppGrant(
            id=name,
            role="app",
            enabled=self.enabled,
            policy_revision=hmac.digest(
                db.cursor_key, context.encode(), "sha256"
            ).hex(),
            granted_permissions=list(self.permissions),
            granted_scopes=list(self.scopes),
        )

    def project(self, db: Database, user: int, app: Application) -> AppModule:
        binding, desc = app.binding, app.description
        if not binding.provider_version:
            raise ApiError(UNAVAILABLE)
        grant = self.narrow(app).grant(db, user, binding.provider, app)
        return AppModule(
            **grant.model_dump(),
            app_revision=app.revision,
            has_settings=True if desc.settings is not None else None,
            name=binding.provider_name or binding.provider,
            version=binding.provider_version,
            description=binding.provider_description,
            ui=app.ui,
            exports=desc.exports,
            requested_permissions=desc.requested_permissions,
            egress_scopes=desc.egress_scopes,
            icon=app.icon is not None,
        ).model_copy(deep=True)


def _decode(row: DictRow | None) -> Access:
    if not row:
        return Access()
    return Access(
        row["enabled"],
        row["subject"],
        row["policy_revision"],
        tuple(row["permissions"]),
        tuple(Scope.model_validate(s) for s in row["approved_scopes"]),
    )


def policies(db: Database, user: int) -> dict[str, Access]:
    with db.connect() as conn:
        return {
            row["module_id"]: _decode(row)
            for row in conn.execute(
                'SELECT * FROM app_access WHERE user_id=%s ORDER BY module_id COLLATE "C"',
                (user,),
            )
            if row["module_id"] not in RETIRED
        }


def policy(db: Database, user: int, name: str, session: bytes | None) -> Access:
    return call_snapshot(db, user, name, session, None)[0]


def call_snapshot(
    db: Database,
    user: int,
    name: str,
    session: bytes | None,
    schema: SettingsSchema | None,
) -> tuple[Access, Values | None]:
    with db.connect() as conn:
        # 快照不决定权限。在同一连接内随后检查会话及策略，交付前不再等待额外的设置查询。
        settings = snapshot(conn, user, name, schema)
        if (
            session is not None
            and not conn.execute(
                "SELECT 1 FROM sessions WHERE user_id=%s AND token_hash=%s AND expires_at>clock_timestamp()",
                (user, session),
            ).fetchone()
        ):
            raise ApiError(UNAUTHORIZED)
        access = _decode(
            conn.execute(
                "SELECT * FROM app_access WHERE user_id=%s AND module_id=%s",
                (user, name),
            ).fetchone()
        )
        return access, settings


def admit(db: Database, app: Application, current: Callable[[], bool]) -> None:
    name = app.binding.provider
    with db.connect() as conn:
        conn.execute("SET LOCAL lock_timeout = '1500ms'")
        conn.execute("SET LOCAL statement_timeout = '5s'")
        # 独占锁还覆盖首次批准时尚不存在的账号行，防止旧绑定在收窄后插入授权。
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('ear.app'),hashtext(%s))", (name,)
        )
        ensure_role(conn, name, "app")
        invalidate_changed(conn, name, app.description.settings)
        for row in conn.execute(
            "SELECT * FROM app_access WHERE module_id=%s ORDER BY user_id FOR UPDATE",
            (name,),
        ):
            old = _decode(row)
            new = old.narrow(app)
            if old != new:
                conn.execute(
                    """UPDATE app_access SET permissions=%s,approved_scopes=%s,policy_revision=%s
                    WHERE module_id=%s AND user_id=%s""",
                    (
                        list(new.permissions),
                        Json([s.model_dump() for s in new.scopes]),
                        uuid7(),
                        name,
                        row["user_id"],
                    ),
                )
        if not current():
            raise ApiError(UNAVAILABLE)


def change_policy(
    db: Database,
    user: int,
    name: str,
    revision: str,
    app: Application | None = None,
    change: AccessChange | None = None,
    current: Callable[[], bool] | None = None,
) -> Access:
    with db.connect() as conn:
        if app is not None:
            conn.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtext('ear.app'),hashtext(%s))",
                (name,),
            )
        if not conn.execute(
            "SELECT id FROM users WHERE id=%s FOR NO KEY UPDATE", (user,)
        ).fetchone():
            raise ApiError(NOT_FOUND)
        old = _decode(
            conn.execute(
                "SELECT * FROM app_access WHERE user_id=%s AND module_id=%s FOR UPDATE",
                (user, name),
            ).fetchone()
        )
        if app is None and (not old.retained() or name in RETIRED):
            raise ApiError(NOT_FOUND)
        if not hmac.compare_digest(
            old.grant(db, user, name, app).policy_revision, revision
        ):
            raise ApiError(STALE_POLICY)
        updated = uuid7()
        if app is None:
            conn.execute(
                """UPDATE app_access SET enabled=false,permissions='{}',approved_scopes='[]',policy_revision=%s
                WHERE user_id=%s AND module_id=%s""",
                (updated, user, name),
            )
            return Access(False, old.subject, updated)
        if (
            change is None
            or current is None
            or name != app.binding.provider
            or not current()
        ):
            raise ApiError(UNAVAILABLE)
        desc = app.description
        scopes = {s.id: s for s in desc.egress_scopes}
        if (
            not set(change.granted_permissions) <= set(desc.requested_permissions)
            or not set(change.granted_scope_ids) <= scopes.keys()
        ):
            raise ApiError(VALIDATION_ERROR)
        permissions = tuple(sorted(change.granted_permissions))
        approved = tuple(scopes[key] for key in sorted(change.granted_scope_ids))
        if not change.enabled and (
            not set(permissions) <= set(old.permissions)
            or any(s not in old.scopes for s in approved)
        ):
            raise ApiError(DENIED)
        subject = old.subject or uuid7()
        conn.execute(
            """INSERT INTO app_access(module_id,user_id,subject,policy_revision,enabled,permissions,approved_scopes)
            VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(module_id,user_id) DO UPDATE SET
            policy_revision=excluded.policy_revision,enabled=excluded.enabled,
            permissions=excluded.permissions,approved_scopes=excluded.approved_scopes""",
            (
                name,
                user,
                subject,
                updated,
                change.enabled,
                list(permissions),
                Json([s.model_dump() for s in approved]),
            ),
        )
        if not current():
            raise ApiError(STALE_POLICY)
        return Access(change.enabled, subject, updated, permissions, approved)
