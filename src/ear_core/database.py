"""PostgreSQL 是元数据的唯一来源。文件目录必须与数据库属于同一个实例。"""

import os
import secrets
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import LiteralString, cast
from uuid import UUID, uuid7

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Json
from pydantic import SecretStr

from .config import StorageConfig
from .processing.registry import CONVERSATION
from .raw_data.models import RawData
from .records.base import insert_base

SCHEMA_VERSION = 4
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

    @contextmanager
    def connect(self) -> Generator[psycopg.Connection[DictRow]]:
        # 鉴权和数据操作可能使用不同连接，不能把旧实例的账号编号带到新实例。
        with _connect(self.dsn) as conn:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            row = conn.execute(
                "SELECT instance_id, schema_version FROM ear_instance WHERE singleton"
            ).fetchone()
            if (
                not row
                or row["instance_id"] != self.instance_id
                or row["schema_version"] != SCHEMA_VERSION
            ):
                raise InstanceChanged("数据库实例或版本发生变化，请停服核对")
            yield conn

    def check_directory(self) -> None:
        marker = self.directory / ".ear-instance"
        if marker.read_text(encoding="ascii") != str(self.instance_id):
            raise ValueError("原件目录与数据库不属于同一实例")


def _install_records(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "records.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))


def _install_processing(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "processing.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))


def _install_modules(conn: psycopg.Connection[DictRow]) -> None:
    sql = (SQL_DIR / "apps.sql").read_text(encoding="utf-8")
    conn.execute(cast(LiteralString, sql))
    # 保持 v4 对话登记兼容，只有显式绑定受审交付后才会调度。
    definition = {
        "id": CONVERSATION.id,
        "name": "对话处理器",
        "role": "processor",
        "version": CONVERSATION.version,
    }
    conn.execute(
        """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages)
        VALUES (%s,%s,%s,%s,'{}')""",
        (CONVERSATION.id, uuid7(), uuid7(), Json(definition)),
    )


def _upgrade_v1(conn: psycopg.Connection[DictRow], db: Database) -> None:
    # DDL、分批读取的回填和版本切换只提交一次。
    _install_records(conn)
    with conn.cursor(name="ear_backfill") as cursor:
        cursor.execute("SELECT * FROM raw_data")
        for raw in cursor:
            insert_base(conn, RawData.model_validate(raw))
    db.check_directory()
    conn.execute("UPDATE ear_instance SET schema_version = 2 WHERE singleton")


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
            # 旧版业务事务也先读实例表。停服后再显式升级，若库仍在使用则直接拒绝。
            conn.execute(
                "LOCK TABLE ear_instance, raw_data IN ACCESS EXCLUSIVE MODE NOWAIT"
            )
        row = conn.execute("SELECT * FROM ear_instance WHERE singleton").fetchone()
        if row is None or row["schema_version"] not in (
            (1, 2, 3, SCHEMA_VERSION) if upgrade else (SCHEMA_VERSION,)
        ):
            raise ValueError("实例未初始化或数据库版本不匹配")
        db = Database(
            storage.dsn,
            directory,
            row["instance_id"],
            row["cursor_key"],
            storage.max_upload_bytes,
        )
        db.check_directory()
        if upgrade and row["schema_version"] < SCHEMA_VERSION:
            if row["schema_version"] == 1:
                _upgrade_v1(conn, db)
            if row["schema_version"] < 3:
                _install_processing(conn)
            _install_modules(conn)
            db.check_directory()
            conn.execute(
                "UPDATE ear_instance SET schema_version = %s WHERE singleton",
                (SCHEMA_VERSION,),
            )
        return db
