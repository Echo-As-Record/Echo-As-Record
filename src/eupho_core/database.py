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

SCHEMA_VERSION = 3
INSTANCE_MARKER = ".eupho-instance"
_WRITER_LOCK = (0x455550, 0x484F)  # EUP / HO：会话锁和写入资格检查共用。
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
    _owner: tuple[int, datetime] | None = field(default=None, repr=False)

    @contextmanager
    def writer(self) -> Generator[Database]:
        """持有整个服务生命周期，不能仅依据一个 Tenon 运行根或监听端口判定唯一写者。"""
        with _connect(self.dsn) as owner:
            owner.autocommit = True
            row = owner.execute(
                """SELECT pid,backend_start FROM pg_stat_activity WHERE pid=pg_backend_pid()
                AND pg_try_advisory_lock(%s,%s)""",
                _WRITER_LOCK,
            ).fetchone()
            if not row:
                raise InstanceChanged("此数据库已有运行中的 Core")
            # 上一代锁连接意外断开时，先排空已获准的旧事务，再允许恢复队列。
            with owner.transaction():
                owner.execute(
                    "SELECT 1 FROM eupho_instance WHERE singleton FOR UPDATE NOWAIT"
                )
            db = replace(self, _owner=(row["pid"], row["backend_start"]))
            with db.connect():
                db.check_directory()
            # 收尾上一代任务，再开放入口。
            from .processing.live_tasks import recover_interrupted

            recover_interrupted(db)
            yield db

    @contextmanager
    def connect(self) -> Generator[psycopg.Connection[DictRow]]:
        # 鉴权和数据操作可能使用不同连接，不能把旧实例的账号编号带到新实例。
        with _connect(self.dsn) as conn:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            row = conn.execute(
                "SELECT instance_id, schema_version FROM eupho_instance WHERE singleton FOR SHARE"
                if self._owner
                else "SELECT instance_id, schema_version FROM eupho_instance WHERE singleton"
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
                WHERE l.locktype='advisory' AND l.classid=%s AND l.objid=%s AND l.objsubid=2
                AND l.granted AND l.mode='ExclusiveLock' AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())
                AND l.pid=%s AND a.backend_start=%s""",
                    (*_WRITER_LOCK, *self._owner),
                ).fetchone()
            ):
                raise InstanceChanged("Core 已失去此实例的写入资格")
            yield conn

    def check_directory(self) -> None:
        marker = self.directory / INSTANCE_MARKER
        if marker.read_text(encoding="ascii") != str(self.instance_id):
            raise ValueError("原件目录与数据库不属于同一实例")


def _apply_sql(conn: psycopg.Connection[DictRow], name: LiteralString) -> None:
    # 只执行随包交付的静态 SQL，初始化和逐版升级使用同一份定义。
    sql = (SQL_DIR / name).read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))


def open_database(
    storage: StorageConfig,
    base: Path,
    *,
    initialize: bool = False,
    admin: tuple[str, str] | None = None,
    managed: bool = False,
) -> Database:
    if not conninfo_to_dict(storage.dsn.get_secret_value()).get("dbname"):
        raise ValueError("必须显式指定独立的数据库名")
    directory = (base / storage.directory).resolve()
    marker = directory / INSTANCE_MARKER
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
            for name in (
                "schema.sql",
                "records.sql",
                "processing.sql",
                "apps.sql",
                "settings.sql",
                "admin_settings.sql",
                "partial_results.sql",
            ):
                _apply_sql(conn, name)
            instance_id = uuid7()
            conn.execute(
                "INSERT INTO eupho_instance (schema_version, instance_id, cursor_key) VALUES (%s, %s, %s)",
                (SCHEMA_VERSION, instance_id, secrets.token_bytes(32)),
            )
            if admin is not None:
                from .auth import initialize_admin

                initialize_admin(conn, *admin)
                conn.execute(
                    "UPDATE eupho_instance SET admin_initialized=true WHERE singleton"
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

        if conn.execute(
            "SELECT to_regclass('eupho_instance') AS relation"
        ).fetchone() == {"relation": None}:
            raise ValueError("不是已初始化的 Eupho 数据库")
        row = conn.execute("SELECT * FROM eupho_instance WHERE singleton").fetchone()
        if row is None or row["schema_version"] not in (1, 2, SCHEMA_VERSION):
            raise ValueError("实例未初始化或数据库版本不匹配")
        if row["instance_id"].version != 7 or len(row["cursor_key"]) != 32:
            raise ValueError("实例身份或游标密钥不合法")
        db = Database(
            storage.dsn,
            directory,
            row["instance_id"],
            row["cursor_key"],
        )
        db.check_directory()
        if row["schema_version"] != SCHEMA_VERSION:
            if not managed:
                raise ValueError("需要由 Tenon 中的 Core 迁移")
            _upgrade(conn, row)
            db.check_directory()
        if managed:
            _check_managed(conn)
        return db


def _upgrade(conn: psycopg.Connection[DictRow], original: DictRow) -> None:
    """只升级已绑定的独立 Eupho 实例。整个升级链与启动校验共用一个事务。"""
    if not conn.execute(
        "SELECT 1 WHERE pg_try_advisory_xact_lock(%s,%s)", _WRITER_LOCK
    ).fetchone():
        raise InstanceChanged("升级前必须先停止旧写者")
    conn.execute(
        "LOCK TABLE eupho_instance, processing_tasks IN ACCESS EXCLUSIVE MODE NOWAIT"
    )
    if (
        conn.execute("SELECT * FROM eupho_instance WHERE singleton").fetchone()
        != original
    ):
        raise InstanceChanged("升级前实例身份或版本发生变化")
    if original["schema_version"] == 1:
        if not conn.execute("SELECT 1 FROM users WHERE is_admin LIMIT 1").fetchone():
            raise ValueError("原实例未完成管理员初始化")
        _apply_sql(conn, "admin_settings.sql")
        conn.execute(
            "UPDATE eupho_instance SET schema_version=2,admin_initialized=true WHERE singleton"
        )
    _apply_sql(conn, "partial_results.sql")
    conn.execute(
        "UPDATE eupho_instance SET schema_version=3 WHERE singleton AND schema_version=2"
    )


def _check_managed(conn: psycopg.Connection[DictRow]) -> None:
    # 与迁移共用事务。校验失败不提交半套库；重启绝不依据是否仍有管理员来重置账号。
    if not conn.execute(
        """SELECT 1 FROM eupho_instance i JOIN admin_settings a USING(singleton)
        WHERE singleton AND i.admin_initialized AND i.schema_version=%s""",
        (SCHEMA_VERSION,),
    ).fetchone():
        raise ValueError("实例初始化未完成")
    if conn.execute("""SELECT 1 FROM unnest(ARRAY['users','sessions','raw_data','module_roles',
        'app_access','processor_access','processing_tasks','processing_requests','module_settings',
        'record_formats','records']) name WHERE to_regclass(name) IS NULL LIMIT 1""").fetchone():
        raise ValueError("实例存储不完整")
    if not conn.execute("""SELECT 1 FROM pg_attribute
        WHERE attrelid='processing_tasks'::regclass AND attname='coverage'
        AND atttypid='jsonb'::regtype AND NOT attnotnull AND NOT attisdropped""").fetchone():
        raise ValueError("处理任务存储不完整")
