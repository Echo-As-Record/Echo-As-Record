"""账号与安装的目录投影。客户端只见公开字段，不返回交付证明、运行路径或绑定。"""

from dataclasses import dataclass
from uuid import UUID, uuid7

from psycopg.rows import DictRow

from src.tenon_rpc import Link

from ..database import Database
from ..http.errors import (
    NOT_FOUND,
    UNAUTHORIZED,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
)
from ..processing import grants
from ..processing.declarations import InputRule
from ..processing.registry import ADAPTERS, RETIRED, from_definition
from ..processing.tasks import (
    STALE,
    Access,
    access_in_transaction,
    module_policy_revision,
)
from .models import AccessChange, Definition, Module, Object

DISABLED = ErrorDefinition("module-disabled", "此账号尚未启用该模块", 403)
DENIED = ErrorDefinition("permission-denied", "当前账号未授予所需权限", 403)
STALE_POLICY = ErrorDefinition("policy-conflict", "授权设置已变化，请重新读取", 409)
STALE_APP = ErrorDefinition("app-revision-mismatch", "应用交付已变化，请重新加载", 409)
UNAVAILABLE = ErrorDefinition("service-unavailable", "指定应用服务暂不可用", 503)


@dataclass(frozen=True)
class Installation:
    definition: Definition
    installation_id: UUID
    revision: UUID
    enabled: bool
    policy_revision: str
    permissions: list[str]
    scopes: list[str]
    icon: bool
    subject: UUID | None
    proof: bytes | None
    processor_revision: UUID | None
    granted_inputs: list[InputRule] | None = None
    input_confirmation_required: bool | None = None

    def project(self, link: Link | None) -> Module:
        exports = self.definition.exports or []
        count = sum(
            1
            for e in exports
            if link and link.select(e.service, self.definition.id, e.version)
        )
        spec = self.definition.processor
        if (
            self.definition.role == "processor"
            and spec
            and link
            and (self.definition.id in ADAPTERS or spec.task_protocol == "1.0")
        ):
            count = int(
                link.select(spec.service, self.definition.id, spec.version) is not None
            )
        status = (
            "unavailable"
            if not count
            else "partial"
            if count < len(exports)
            else "available"
        )
        return Module.model_validate(
            self.definition.model_dump()
            | {
                "granted_inputs": self.granted_inputs,
                "input_confirmation_required": self.input_confirmation_required,
                "installation_id": self.installation_id,
                "app_revision": self.revision,
                "enabled": self.enabled,
                "policy_revision": self.policy_revision,
                "granted_permissions": self.permissions,
                "granted_scope_ids": self.scopes,
                "icon": self.icon,
                "availability": status,
            }
        )

    def require(self, revision: UUID) -> None:
        if self.revision != revision:
            raise ApiError(STALE_APP)
        if not self.enabled:
            raise ApiError(DISABLED)


# 旧库可能保留已退役处理器的安装和授权；不展示、不可操作，也不清理历史数据。
_VISIBLE = """(m.definition->>'role' <> 'processor' OR m.id=ANY(%(processors)s)
    OR (m.id <> ALL(%(retired)s) AND json_typeof(m.definition->'processor')='object'))"""


def _params(user: int) -> Object:
    return {"user": user, "processors": list(ADAPTERS), "retired": list(RETIRED)}


# 不读页面或图标正文。处理器沿用原表，不能产生两份彼此矛盾的开关。
_SELECT = (
    """SELECT m.id,m.installation_id,m.app_revision,m.definition,m.proof_digest,m.icon IS NOT NULL AS has_icon,
       a.subject,a.permissions,a.scopes, coalesce(p.enabled,a.enabled,false) AS enabled,
       coalesce(p.policy_revision,a.policy_revision) AS policy_revision,p.policy_revision AS processor_revision,
       a.policy_revision AS scope_revision
       FROM module_installations m LEFT JOIN module_access a ON a.installation_id=m.installation_id AND a.user_id=%(user)s
       LEFT JOIN processor_access p ON p.processor=m.id AND p.user_id=%(user)s AND m.definition->>'role'='processor'
       WHERE """
    + _VISIBLE
)


def _decode(db: Database, user: int, row: DictRow) -> Installation:
    definition = Definition.model_validate(row["definition"])
    approved = None
    pending = None
    scope_revision = None
    if definition.role == "processor":
        proc = from_definition(row["definition"])
        if not proc:
            raise ApiError(NOT_FOUND)
        definition.processor = proc.spec
        if proc.id in ADAPTERS:
            approved = proc.spec.inputs if row["enabled"] else []
            pending = False
        else:
            scope_revision = row["scope_revision"]
            allowed = grants.decode(row["scopes"] or [])
            approved = grants.describe(allowed)
            pending = scope_revision is not None and grants.needs_confirmation(
                allowed, proc.spec
            )
    rev = module_policy_revision(
        db,
        user,
        row["installation_id"],
        row["app_revision"],
        row["policy_revision"],
        scope_revision,
    )
    return Installation(
        definition,
        row["installation_id"],
        row["app_revision"],
        row["enabled"],
        rev,
        row["permissions"] or [],
        [] if definition.role == "processor" else row["scopes"] or [],
        row["has_icon"],
        row["subject"],
        row["proof_digest"],
        row["processor_revision"],
        approved,
        pending,
    )


def catalog(db: Database, user: int) -> list[Installation]:
    with db.connect() as conn:
        return [
            _decode(db, user, r)
            for r in conn.execute(
                _SELECT + ' ORDER BY m.id COLLATE "C"',
                _params(user),
            )
        ]


def lookup(
    db: Database, user: int, installation: UUID, session: bytes | None = None
) -> Installation:
    with db.connect() as conn:
        row = conn.execute(
            _SELECT + " AND m.installation_id=%(installation)s",
            _params(user) | {"installation": installation},
        ).fetchone()
        if not row:
            raise ApiError(NOT_FOUND)
        if (
            session is not None
            and not conn.execute(
                "SELECT 1 FROM sessions WHERE user_id=%s AND token_hash=%s AND expires_at>clock_timestamp()",
                (user, session),
            ).fetchone()
        ):
            raise ApiError(UNAUTHORIZED)
        return _decode(db, user, row)


def change_access(
    db: Database, user: int, installation: UUID, change: AccessChange
) -> Installation:
    with db.connect() as conn:
        # 锁定安装后再取最新策略，避免初次并发添加的空行竞争。
        if not conn.execute(
            "SELECT 1 FROM module_installations WHERE installation_id=%s FOR UPDATE",
            (installation,),
        ).fetchone():
            raise ApiError(NOT_FOUND)
        params = _params(user) | {"installation": installation}
        query = _SELECT + " AND m.installation_id=%(installation)s"
        current = conn.execute(query, params).fetchone()
        if not current:
            raise ApiError(NOT_FOUND)
        old = _decode(db, user, current)
        if change.base_policy_revision != old.policy_revision:
            raise ApiError(STALE_POLICY)
        permissions = set(change.granted_permissions)
        scopes = set(change.granted_scope_ids)
        if not permissions <= set(
            old.definition.requested_permissions
        ) or not scopes <= {s.id for s in old.definition.egress_scopes}:
            raise ApiError(VALIDATION_ERROR)
        if not change.enabled and (
            permissions - set(old.permissions) or scopes - set(old.scopes)
        ):
            raise ApiError(DENIED)
        if change.confirm_processor_inputs and (
            old.definition.role != "processor" or not change.enabled
        ):
            raise ApiError(VALIDATION_ERROR)
        if old.definition.role == "processor":
            proc = from_definition(current["definition"])
            if not proc:
                raise ApiError(NOT_FOUND)
            try:
                access_in_transaction(
                    conn,
                    user,
                    proc,
                    Access(
                        enabled=change.enabled, policy_revision=old.processor_revision
                    ),
                    confirm_inputs=change.confirm_processor_inputs,
                )
            except ApiError as exc:
                if exc.definition == STALE:
                    raise ApiError(STALE_POLICY) from None
                raise
        else:
            conn.execute(
                """INSERT INTO module_access(installation_id,user_id,subject,policy_revision,enabled,permissions,scopes)
                VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(installation_id,user_id) DO UPDATE SET
                policy_revision=excluded.policy_revision,enabled=excluded.enabled,permissions=excluded.permissions,scopes=excluded.scopes""",
                (
                    installation,
                    user,
                    uuid7(),
                    uuid7(),
                    change.enabled,
                    sorted(permissions),
                    sorted(scopes),
                ),
            )
        new = conn.execute(query, params).fetchone()
        assert new is not None
        return _decode(db, user, new)


def resource(
    db: Database, user: int, installation: UUID, revision: UUID, key: str
) -> bytes | Object:
    if key not in ("icon", "default", "desktop", "phone"):
        raise ApiError(NOT_FOUND)
    with db.connect() as conn:
        row = conn.execute(
            """SELECT m.app_revision,m.icon,m.pages->%(key)s::text AS page, a.enabled
            FROM module_installations m LEFT JOIN module_access a ON a.installation_id=m.installation_id AND a.user_id=%(user)s
            WHERE m.installation_id=%(installation)s AND """
            + _VISIBLE,
            _params(user) | {"key": key, "installation": installation},
        ).fetchone()
        if not row:
            raise ApiError(NOT_FOUND)
        if row["app_revision"] != revision:
            raise ApiError(STALE_APP)
        if key != "icon" and not row["enabled"]:
            raise ApiError(DISABLED)
        value = row["icon"] if key == "icon" else row["page"]
        if value is None:
            raise ApiError(NOT_FOUND)
        return value
