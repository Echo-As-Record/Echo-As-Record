"""持久业务角色与 v4 授权切换。在线准入不依赖旧安装、页面或交付证明。"""

import json
from uuid import uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json
from pydantic import TypeAdapter

from .modules.models import Definition, ModuleName, Scope
from .processing.registry import LEGACY, RETIRED

_NAME = TypeAdapter(ModuleName)
_STRINGS = TypeAdapter(list[str])


def _remember(conn: Connection[DictRow], name: str, role: str) -> None:
    _NAME.validate_python(name, strict=True)
    if (
        any(len(part) > 64 for part in name.split("."))
        or name == "eupho.core.main"
        or role not in ("app", "processor")
        or (name in LEGACY and role != "processor")
    ):
        raise ValueError("invalid module role or identity")
    # 唯一键仲裁首次并发准入；后到者只核对已提交的角色，绝不覆盖。
    conn.execute(
        "INSERT INTO module_roles(module_id,role) VALUES (%s,%s) ON CONFLICT DO NOTHING",
        (name, role),
    )
    if conn.execute(
        "SELECT role FROM module_roles WHERE module_id=%s FOR SHARE", (name,)
    ).fetchone() != {"role": role}:
        raise ValueError("conflicting module role")


def ensure_role(conn: Connection[DictRow], name: str, role: str) -> None:
    """与本次准入共用事务；没有业务授权也不能改变已有业务身份。"""
    if name in RETIRED:
        raise ValueError("retired module identity")
    if (
        role == "app"
        and conn.execute(
            "SELECT 1 FROM processor_access WHERE processor=%s LIMIT 1", (name,)
        ).fetchone()
    ):
        raise ValueError("conflicting module role")
    _remember(conn, name, role)


def _unambiguous(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # v4 的 json（非 jsonb）允许重复键，不能默认采用最后一个 role 或 scope。
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("ambiguous v4 definition")
    return value


def _check_bounds(
    permissions: list[str], scopes: list[str], allowed: set[str], declared: set[str]
) -> None:
    if (
        len(set(permissions)) != len(permissions)
        or len(set(scopes)) != len(scopes)
        or not set(permissions) <= allowed
        or not set(scopes) <= declared
        or bool(scopes) != ("data.egress" in permissions)
    ):
        raise ValueError("invalid v4 app permissions or egress scopes")


def _copy_app(
    conn: Connection[DictRow], definition: Definition, installation: DictRow
) -> None:
    if definition.processor is not None or not installation["has_proof"]:
        raise ValueError("mixed v4 app and processor identity")
    allowed: set[str] = set(definition.requested_permissions)
    scopes: dict[str, Scope] = {s.id: s for s in definition.egress_scopes}
    if len(scopes) != len(definition.egress_scopes) or len(scopes) > 32:
        raise ValueError("ambiguous v4 app scopes")
    _check_bounds(
        list(definition.requested_permissions), list(scopes), allowed, set(scopes)
    )
    for export in definition.exports or []:
        if not export.needs.keys() <= set(export.methods):
            raise ValueError("undeclared v4 app method")
        for need in export.needs.values():
            _check_bounds(list(need.permissions), need.scope_ids, allowed, set(scopes))

    retired = definition.id in RETIRED
    for row in conn.execute(
        """SELECT user_id,subject,enabled,permissions,scopes FROM module_access
           WHERE installation_id=%s""",
        (installation["installation_id"],),
    ):
        permissions = _STRINGS.validate_python(row["permissions"], strict=True)
        ids = _STRINGS.validate_python(row["scopes"], strict=True)
        _check_bounds(permissions, ids, allowed, set(scopes))
        # 只解引用本人实际批准的 ID。保留停用状态和分区，退役项的上限仅留离线档案。
        approved = [scopes[key].model_dump(mode="json") for key in ids]
        conn.execute(
            """INSERT INTO app_access(module_id,user_id,subject,policy_revision,enabled,permissions,approved_scopes)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                definition.id,
                row["user_id"],
                row["subject"],
                uuid7(),
                row["enabled"] and not retired,
                [] if retired else permissions,
                Json([] if retired else approved),
            ),
        )


def migrate_roles(conn: Connection[DictRow], *, from_v4: bool) -> None:
    """在版本升级的排他锁内执行；没有安装也须保护历史生产者身份。"""
    for row in conn.execute(
        """SELECT processor FROM processor_access UNION
           SELECT producer FROM records WHERE processing_id IS NOT NULL"""
    ):
        _remember(conn, row["processor"], "processor")
    if not from_v4:
        return
    if conn.execute("""SELECT 1 FROM module_installations m WHERE m.definition->>'role'='app'
        AND (m.proof_digest IS NULL OR octet_length(m.proof_digest)<>32 OR NOT EXISTS
            (SELECT 1 FROM used_deliveries u WHERE u.digest=m.proof_digest)) LIMIT 1""").fetchone():
        raise ValueError("invalid v4 app delivery evidence")
    for row in conn.execute(
        """SELECT id,installation_id,definition::text AS snapshot,proof_digest IS NOT NULL AS has_proof
           FROM module_installations"""
    ):
        definition = Definition.model_validate(
            json.loads(row["snapshot"], object_pairs_hook=_unambiguous)
        )
        if definition.id != row["id"] or not definition.name.strip():
            raise ValueError("inconsistent v4 module identity")
        _remember(conn, definition.id, definition.role)
        if definition.role == "app":
            _copy_app(conn, definition, row)
        elif (
            row["has_proof"]
            or definition.ui is not None
            or definition.exports is not None
            or definition.requested_permissions
            or definition.egress_scopes
            or conn.execute(
                "SELECT 1 FROM module_access WHERE installation_id=%s AND cardinality(permissions)>0 LIMIT 1",
                (row["installation_id"],),
            ).fetchone()
        ):
            raise ValueError("mixed v4 processor and app identity")

    if conn.execute(
        """SELECT 1 FROM module_access a
           LEFT JOIN module_installations m USING (installation_id)
           LEFT JOIN app_access b ON b.module_id=m.id AND b.user_id=a.user_id
           WHERE m.id IS NULL OR (m.definition->>'role'='app' AND
             (b.subject IS DISTINCT FROM a.subject OR b.policy_revision=a.policy_revision)) LIMIT 1"""
    ).fetchone():
        raise ValueError("incomplete v4 app migration")
    # 不覆盖已有档案。移动原表及其索引、约束；证明和旧资源不再处于在线查找路径。
    conn.execute("CREATE SCHEMA legacy_v4")
    conn.execute("REVOKE ALL ON SCHEMA legacy_v4 FROM PUBLIC")
    conn.execute("ALTER TABLE module_installations SET SCHEMA legacy_v4")
    conn.execute("ALTER TABLE module_access SET SCHEMA legacy_v4")
    conn.execute("ALTER TABLE used_deliveries SET SCHEMA legacy_v4")
