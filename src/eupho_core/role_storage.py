"""持久化模块角色，阻止不同角色复用同一身份。"""

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import TypeAdapter

from .modules.models import ModuleName

_NAME = TypeAdapter(ModuleName)


def ensure_role(conn: Connection[DictRow], name: str, role: str) -> None:
    """与本次准入共用事务；没有业务授权也不能改变已有业务身份。"""
    _NAME.validate_python(name, strict=True)
    if (
        any(len(part) > 64 for part in name.split("."))
        or name == "eupho.core.main"
        or role not in ("app", "processor")
    ):
        raise ValueError("invalid module role or identity")
    if (
        role == "app"
        and conn.execute(
            "SELECT 1 FROM processor_access WHERE processor=%s LIMIT 1", (name,)
        ).fetchone()
    ):
        raise ValueError("conflicting module role")
    # 唯一键仲裁首次并发准入；后到者只核对已提交的角色，绝不覆盖。
    conn.execute(
        "INSERT INTO module_roles(module_id,role) VALUES (%s,%s) ON CONFLICT DO NOTHING",
        (name, role),
    )
    if conn.execute(
        "SELECT role FROM module_roles WHERE module_id=%s FOR SHARE", (name,)
    ).fetchone() != {"role": role}:
        raise ValueError("conflicting module role")
