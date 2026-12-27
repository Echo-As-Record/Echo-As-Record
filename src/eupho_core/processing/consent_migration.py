"""dev0-2 离线切换中的一次性处理器授权步骤；不负责切换数据库版本。"""

from uuid import uuid7

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow

from ..modules.models import Definition
from . import grants
from .declarations import DeclaredProcessor
from .registry import LEGACY, RETIRED


def _approved(row: DictRow) -> set[grants.Atom]:
    name = row["processor"]
    snapshot = row["definition"]
    if (
        not row["enabled"]
        or name in RETIRED
        or name == "eupho.core.main"
        or snapshot is None
        or snapshot.get("id") != name
        or snapshot.get("role") != "processor"
    ):
        return set()

    definition = Definition.model_validate(snapshot)
    if not definition.name.strip() or any(len(part) > 64 for part in name.split(".")):
        return set()
    if (
        definition.ui is not None
        or definition.exports is not None
        or definition.requested_permissions
        or definition.egress_scopes
        or row["permissions"]
    ):
        # 处理器不使用 App 授权；混合角色的快照不能证明输入授权。
        return set()

    legacy = LEGACY.get(name)
    spec = definition.processor
    if spec is None:
        # 原版只有开关，没有独立确认行。两种状态并存时不猜测哪份有效。
        if legacy and definition.version == legacy.version and row["confirmed"] is None:
            return grants.atoms(legacy.spec)
        return set()

    if not row["confirmed"]:
        return set()
    if legacy and (spec.task_protocol is None or spec.service != legacy.service):
        return set()
    if not legacy and spec.context_fields:
        return set()  # v4 仅允许已审核的内置迁移声明上下文字段。
    # 目录的 version 只是字符串；按 v4 处理器声明校验软件版本。
    DeclaredProcessor(
        id=name, name=definition.name, version=definition.version, spec=spec
    )
    # 即使同名内置已切换，也不能缺少当前安装、当前账号的确认或突破冻结上限。
    scopes = row["scopes"]
    if not all(isinstance(value, str) for value in scopes):
        raise ValueError("invalid v4 processor scopes")
    approved = grants.decode(scopes)
    grants.describe(approved)  # 先校验完整旧范围，不以交集掩盖畸形数据。
    allowed = grants.atoms(spec)
    if legacy:
        allowed = grants.intersect(allowed, grants.atoms(legacy.spec))
    return grants.intersect(approved, allowed)


def migrate_processor_grants(conn: Connection[DictRow]) -> None:
    """只回填 v4 开关行。由调用者在同一事务中继续升级、核验并决定提交。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("processor migration requires an outer transaction")
    with conn.transaction():
        conn.execute("LOCK TABLE ear_instance IN ACCESS EXCLUSIVE MODE NOWAIT")
        instance = conn.execute(
            """SELECT schema_version, current_setting('transaction_isolation') AS isolation
               FROM ear_instance WHERE singleton"""
        ).fetchone()
        if not instance or instance["schema_version"] != 4:
            raise ValueError("processor migration requires schema version 4")
        # 外层若已固定旧快照，即使锁成功也可能看不到刚提交的撤权或在途任务。
        if instance["isolation"] != "read committed":
            raise ValueError("processor migration requires READ COMMITTED")
        conn.execute(
            """LOCK TABLE module_installations, module_access, processor_access, processing_tasks
               IN ACCESS EXCLUSIVE MODE NOWAIT"""
        )
        if conn.execute(
            "SELECT 1 FROM processing_tasks WHERE status IN ('queued','running') LIMIT 1"
        ).fetchone():
            raise ValueError("pending processor tasks")

        # 不用 IF NOT EXISTS：禁止再次从遗留表覆盖已迁移、可能已经撤销的授权。
        conn.execute(
            "ALTER TABLE processor_access ADD COLUMN approved_inputs text[] NOT NULL DEFAULT '{}'"
        )
        rows = conn.execute(
            """SELECT p.user_id, p.processor, p.enabled, m.definition,
                      a.enabled AS confirmed, a.permissions, a.scopes
               FROM processor_access p
               LEFT JOIN module_installations m ON m.id=p.processor
               LEFT JOIN module_access a ON a.installation_id=m.installation_id AND a.user_id=p.user_id"""
        )
        for row in rows:
            approved = _approved(row)
            conn.execute(
                """UPDATE processor_access SET enabled=%s, approved_inputs=%s, policy_revision=%s
                   WHERE user_id=%s AND processor=%s""",
                (
                    bool(approved),
                    grants.encode(approved),
                    uuid7(),
                    row["user_id"],
                    row["processor"],
                ),
            )
