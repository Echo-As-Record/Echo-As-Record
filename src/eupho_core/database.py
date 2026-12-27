"""PostgreSQL 是元数据的唯一来源。文件目录必须与数据库属于同一个实例。"""

import os
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import LiteralString, cast
from uuid import UUID, uuid7

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row
from pydantic import SecretStr

from .config import StorageConfig
from .raw_data.models import RawData
from .records.base import insert_base

SCHEMA_VERSION = 7
SQL_DIR = Path(__file__).resolve().parent / "sql"


class InstanceChanged(RuntimeError):
    """已打开的实例不再指向原来的数据库或版本。"""


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _connect(dsn: SecretStr) -> psycopg.Connection[DictRow]:
    return psycopg.Connection[DictRow].connect(
        dsn.get_secret_value(),
        row_factory=dict_row,
        connect_timeout=5,
        options="-c timezone=UTC -c synchronous_commit=on",
    )


@dataclass(frozen=True)
class Database:
    dsn: SecretStr = field(repr=False)
    directory: Path
    instance_id: UUID
    cursor_key: bytes = field(repr=False)
    max_upload_bytes: int
    _owner: tuple[int, datetime] | None = field(default=None, repr=False)

    @contextmanager
    def writer(self) -> Generator[Database]:
        """持有整个服务生命周期，不能仅依据一个 Tenon 运行根或监听端口判定唯一写者。"""
        with _connect(self.dsn) as owner:
            owner.autocommit = True
            row = owner.execute("""SELECT pid,backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()
                AND pg_try_advisory_lock(454152,4345)""").fetchone()
            if not row:
                raise InstanceChanged("此数据库已有运行中的 Core")
            # 上一代锁连接意外断开时，先排空已获准的旧事务，再允许恢复队列。
            with owner.transaction():
                owner.execute(
                    "SELECT 1 FROM ear_instance WHERE singleton FOR UPDATE NOWAIT"
                )
            db = replace(self, _owner=(row["pid"], row["backend_start"]))
            with db.connect():
                db.check_directory()
            # 独立 HTTP 和 Tenon 两种启动方式都须收尾上一代任务，再开放入口。
            from .processing.live_tasks import recover_interrupted

            recover_interrupted(db)
            yield db

    @contextmanager
    def connect(self) -> Generator[psycopg.Connection[DictRow]]:
        # 鉴权和数据操作可能使用不同连接，不能把旧实例的账号编号带到新实例。
        with _connect(self.dsn) as conn:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            row = conn.execute(
                "SELECT instance_id, schema_version FROM ear_instance WHERE singleton FOR SHARE"
                if self._owner
                else "SELECT instance_id, schema_version FROM ear_instance WHERE singleton"
            ).fetchone()
            if (
                not row
                or row["instance_id"] != self.instance_id
                or row["schema_version"] != SCHEMA_VERSION
            ):
                raise InstanceChanged("数据库实例或版本发生变化，请停服核对")
            if (
                self._owner
                and not conn.execute(
                    """SELECT 1 FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid
                WHERE l.locktype='advisory' AND l.classid=454152 AND l.objid=4345 AND l.objsubid=2
                AND l.granted AND l.mode='ExclusiveLock' AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
                AND l.pid=%s AND a.backend_start=%s""",
                    self._owner,
                ).fetchone()
            ):
                raise InstanceChanged("Core 已失去此实例的写入资格")
            yield conn

    def check_directory(self) -> None:
        marker = self.directory / ".ear-instance"
        if marker.read_text(encoding="ascii") != str(self.instance_id):
            raise ValueError("原件目录与数据库不属于同一实例")


def _allow_eupho_base(conn: psycopg.Connection[DictRow]) -> None:
    # v2–v6 的最后一个表级 CHECK 没有显式命名。仅替换已知表达式，
    # 避免在约束被重排或手工更改后误删其他业务约束。
    old = conn.execute("""SELECT pg_get_expr(conbin, conrelid) AS expression
        FROM pg_catalog.pg_constraint WHERE conrelid='records'::regclass
        AND conname='records_check5' AND contype='c' AND convalidated""").fetchone()
    if not old or old["expression"] != (
        "((type <> 'base'::text) OR ((producer = 'ear.core.main'::text) AND (format IS NULL)))"
    ):
        raise ValueError("无法确认旧基础记录来源约束")
    conn.execute("""ALTER TABLE records DROP CONSTRAINT records_check5,
        ADD CONSTRAINT records_base_source CHECK (type <> 'base' OR
        (producer IN ('ear.core.main','eupho.core.main') AND format IS NULL))""")


def _install_records(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "records.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))
    _allow_eupho_base(conn)


def _install_processing(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "processing.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))


def _install_modules(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "apps.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))


def _install_settings(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "settings.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))


def _upgrade_v1(conn: psycopg.Connection[DictRow], db: Database) -> None:
    # DDL、分批读取的回填和版本切换只提交一次。
    _install_records(conn)
    with conn.cursor(name="eupho_backfill") as cursor:
        cursor.execute("SELECT * FROM raw_data")
        for raw in cursor:
            insert_base(conn, RawData.model_validate(raw))
    db.check_directory()


def _counts(conn: psycopg.Connection[DictRow]) -> DictRow:
    row = conn.execute("""SELECT
        (SELECT count(*) FROM users) AS users,
        (SELECT count(*) FROM sessions) AS sessions,
        (SELECT count(*) FROM raw_data) AS sources,
        (SELECT count(*) FROM record_formats) AS formats,
        (SELECT count(*) FROM records) AS records,
        (SELECT count(*) FROM processor_access) AS policies,
        (SELECT count(*) FROM processing_tasks) AS tasks,
        (SELECT count(*) FROM processing_requests) AS receipts""").fetchone()
    assert row is not None
    return row


def _verify_upgrade(
    conn: psycopg.Connection[DictRow], db: Database, before: DictRow, version: int
) -> None:
    db.check_directory()
    instance = conn.execute(
        "SELECT schema_version,instance_id,cursor_key FROM ear_instance WHERE singleton"
    ).fetchone()
    if (
        instance
        != {
            "schema_version": SCHEMA_VERSION,
            "instance_id": db.instance_id,
            "cursor_key": db.cursor_key,
        }
        or _counts(conn) != before
    ):
        raise ValueError("升级改变了实例或业务数据")
    # v5 终态任务已有真实 run_id，只有从更老版本升级的历史不得补造运行标记。
    if (
        version < 5
        and conn.execute(
            "SELECT 1 FROM processing_tasks WHERE run_id IS NOT NULL LIMIT 1"
        ).fetchone()
    ):
        raise ValueError("旧历史出现运行标记")
    from .processing.registry import RENAMED

    if conn.execute(
        """SELECT 1 WHERE to_regclass('module_installations') IS NOT NULL
        OR to_regclass('module_access') IS NOT NULL OR to_regclass('used_deliveries') IS NOT NULL
        OR EXISTS (SELECT 1 FROM processing_tasks WHERE status IN ('queued','running'))
        OR (%s < 6 AND EXISTS (SELECT 1 FROM module_settings))
        OR EXISTS (SELECT 1 FROM processor_access p LEFT JOIN module_roles m ON m.module_id=p.processor
            WHERE m.role IS DISTINCT FROM 'processor' OR p.enabled<>(cardinality(p.approved_inputs)>0 AND NOT (p.processor=ANY(%s))))
        OR EXISTS (SELECT 1 FROM app_access a LEFT JOIN module_roles m USING (module_id)
            WHERE m.role IS DISTINCT FROM 'app' OR (a.enabled AND a.module_id=ANY(%s)))""",
        (version, list(RENAMED), list(RENAMED)),
    ).fetchone():
        raise ValueError("升级后的角色或任务状态不一致")
    # 不接受缺失或尚未验证的历史外键；不能只凭表存在就发布新版本。
    if conn.execute("""SELECT 1 FROM (VALUES
        ('sessions','users'), ('raw_data','users'), ('records','users'), ('records','record_formats'),
        ('processor_access','users'), ('processing_tasks','processor_access'),
        ('processing_requests','processing_tasks'), ('app_access','users'), ('app_access','module_roles'),
        ('module_settings','users'), ('module_settings','module_roles')
        ) AS expected(child,parent) WHERE NOT EXISTS (
           SELECT 1 FROM pg_catalog.pg_constraint WHERE contype='f' AND convalidated
           AND conrelid=to_regclass(child) AND confrelid=to_regclass(parent)) LIMIT 1""").fetchone():
        raise ValueError("升级后缺少业务外键")


def _upgrade(conn: psycopg.Connection[DictRow], db: Database, version: int) -> None:
    # 延迟导入：在线处理器、原件与记录代码也依赖 Database。
    from .role_storage import migrate_roles

    if version >= 2:
        conn.execute(
            "LOCK TABLE records,record_formats IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
        _allow_eupho_base(conn)
    if version >= 3:
        conn.execute(
            "LOCK TABLE processor_access,processing_tasks,processing_requests IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
    if version == 4:
        conn.execute(
            "LOCK TABLE module_installations,module_access,used_deliveries IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
    if version >= 5:
        conn.execute(
            "LOCK TABLE module_roles,app_access IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
        if conn.execute(
            "SELECT 1 FROM processing_tasks WHERE status IN ('queued','running') LIMIT 1"
        ).fetchone():
            raise ValueError("pending processor tasks")
    if version == 6:
        conn.execute("LOCK TABLE module_settings IN ACCESS EXCLUSIVE MODE NOWAIT")
    if version == 1:
        _upgrade_v1(conn, db)
    if version < 3:
        _install_processing(conn)
    if version == 3:
        # 先形成等价的 v4 空安装状态。无安装凭据的旧开关只保留键和历史，不继承权限。
        sql = (SQL_DIR / "v4_apps.sql").read_text(encoding="utf-8")
        conn.execute(cast(LiteralString, sql))
        conn.execute("UPDATE ear_instance SET schema_version=4 WHERE singleton")
    before = _counts(conn)
    if version in (3, 4):
        from .processing.consent_migration import migrate_processor_grants
        from .processing.live_tasks import migrate_live_tasks

        migrate_processor_grants(conn)
        migrate_live_tasks(conn)
    if version < 5:
        _install_modules(conn)
        migrate_roles(conn, from_v4=version >= 3)
    if version < 6:
        _install_settings(conn)
    # 新命名空间不是旧包的别名。预先占用新 ID 时必须人工核查，不能继承其权限或分区。
    if conn.execute("""SELECT 1 FROM module_roles WHERE module_id IN
        ('eupho.core.main','eupho.audio.ambient','eupho.audio.asr') LIMIT 1""").fetchone():
        raise ValueError("Eupho 模块身份已被占用")
    from .processing.registry import RENAMED

    # 保留旧行、原授权范围、终态任务及设置供追溯；不授予新身份任何权限。
    conn.execute(
        """UPDATE processor_access SET enabled=false,policy_revision=gen_random_uuid()
        WHERE enabled AND processor=ANY(%s)""",
        (list(RENAMED),),
    )
    conn.execute(
        """UPDATE app_access SET enabled=false,policy_revision=gen_random_uuid()
        WHERE enabled AND module_id=ANY(%s)""",
        (list(RENAMED),),
    )
    conn.execute(
        "UPDATE ear_instance SET schema_version=%s WHERE singleton", (SCHEMA_VERSION,)
    )
    _verify_upgrade(conn, db, before, version)


def open_database(
    storage: StorageConfig,
    base: Path,
    *,
    initialize: bool = False,
    upgrade: bool = False,
) -> Database:
    if initialize and upgrade:
        raise ValueError("不能同时初始化和升级")
    if not conninfo_to_dict(storage.dsn.get_secret_value()).get("dbname"):
        raise ValueError("必须显式指定独立的数据库名")
    directory = (base / storage.directory).resolve()
    marker = directory / ".ear-instance"
    with _connect(storage.dsn) as conn:
        conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        settings = conn.execute(
            "SELECT current_setting('fsync') AS fsync, current_setting('full_page_writes') AS full_page_writes"
        ).fetchone()
        if (
            not settings
            or settings["fsync"] != "on"
            or settings["full_page_writes"] != "on"
        ):
            raise ValueError("PostgreSQL 必须启用 fsync 和 full_page_writes")
        if initialize:
            occupied = conn.execute(
                """SELECT 1 FROM pg_catalog.pg_class c
                   JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
                   WHERE NOT starts_with(n.nspname, 'pg_') AND n.nspname <> 'information_schema'
                   LIMIT 1"""
            ).fetchone()
            if occupied:
                raise ValueError("初始化需要独立的空数据库")
            # 静态项目 SQL，不拼接配置或请求中的字符串。
            schema = (SQL_DIR / "schema.sql").read_text(encoding="utf-8")
            conn.execute(cast(LiteralString, schema))
            _install_records(conn)
            _install_processing(conn)
            _install_modules(conn)
            _install_settings(conn)
            instance_id = uuid7()
            conn.execute(
                "INSERT INTO ear_instance (schema_version, instance_id, cursor_key) VALUES (%s, %s, %s)",
                (SCHEMA_VERSION, instance_id, secrets.token_bytes(32)),
            )
            directory.mkdir(mode=0o700, exist_ok=True)
            if any(directory.iterdir()):
                raise ValueError("初始化需要空的原件目录")
            with marker.open("x", encoding="ascii") as stream:
                stream.write(str(instance_id))
                stream.flush()
                os.fsync(stream.fileno())
            sync_directory(directory)
            sync_directory(directory.parent)

        if upgrade:
            if conn.execute(
                "SELECT pg_try_advisory_xact_lock(454152,4345) AS locked"
            ).fetchone() != {"locked": True}:
                raise ValueError("须先停止当前 Core")
            # 旧版业务事务也先读实例表。停服后再显式升级，若库仍在使用则直接拒绝。
            conn.execute(
                "LOCK TABLE ear_instance, users, sessions, raw_data IN ACCESS EXCLUSIVE MODE NOWAIT"
            )
        row = conn.execute("SELECT * FROM ear_instance WHERE singleton").fetchone()
        if row is None or row["schema_version"] not in (
            (1, 2, 3, 4, 5, 6, SCHEMA_VERSION) if upgrade else (SCHEMA_VERSION,)
        ):
            raise ValueError("实例未初始化或数据库版本不匹配")
        if row["instance_id"].version != 7 or len(row["cursor_key"]) != 32:
            raise ValueError("实例身份或游标密钥不合法")
        db = Database(
            storage.dsn,
            directory,
            row["instance_id"],
            row["cursor_key"],
            storage.max_upload_bytes,
        )
        db.check_directory()
        if upgrade and row["schema_version"] < SCHEMA_VERSION:
            _upgrade(conn, db, row["schema_version"])
        return db
