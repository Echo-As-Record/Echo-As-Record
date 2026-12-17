"""PostgreSQL 是元数据的唯一来源。文件目录必须与数据库属于同一个实例。"""

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import LiteralString, cast
from uuid import UUID, uuid7

import psycopg
from psycopg.rows import DictRow, dict_row
from pydantic import SecretStr

from config import StorageConfig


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

    def connect(self) -> psycopg.Connection[DictRow]:
        return _connect(self.dsn)


def open_database(
    storage: StorageConfig, base: Path, *, initialize: bool = False
) -> Database:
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
            # 静态项目 SQL，不拼接配置或请求中的字符串。
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            conn.execute(cast(LiteralString, schema))
            instance_id = uuid7()
            conn.execute(
                "INSERT INTO ear_instance (schema_version, instance_id, cursor_key) VALUES (1, %s, %s)",
                (instance_id, secrets.token_bytes(32)),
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

        row = conn.execute("SELECT * FROM ear_instance WHERE singleton").fetchone()
        if row is None or row["schema_version"] != 1:
            raise ValueError("实例未初始化或数据库版本不匹配")
        if marker.read_text(encoding="ascii") != str(row["instance_id"]):
            raise ValueError("原件目录与数据库不属于同一实例")
        return Database(
            storage.dsn,
            directory,
            row["instance_id"],
            row["cursor_key"],
            storage.max_upload_bytes,
        )
