"""数据库测试只连接显式指定的本地临时集群，每个用例单独建库。"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from src.eupho_core.config import StorageConfig, load_config
from src.eupho_core.database import open_database


def new_test_database(socket: Path) -> str:
    if not socket.is_absolute() or not (socket / ".s.PGSQL.5432").is_socket():
        raise ValueError("需要临时 PostgreSQL 的绝对套接字目录")
    dsn = make_conninfo(host=str(socket), user="postgres", dbname="postgres", port=5432)
    name = "eupho_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute("SHOW cluster_name").fetchone() != ("eupho_integration",):
            raise ValueError("拒绝连接非测试集群")
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return make_conninfo(dsn, dbname=name)


def initialize_test_instance(config: Path) -> UUID:
    """只允许在新建的独立测试库初始化实例。"""
    if os.getuid() == 0 or not __debug__ or not config.is_absolute():
        raise ValueError("expected non-root fixture and absolute paths")
    config = config.resolve(strict=True)
    settings = load_config(config)
    storage = settings.storage
    if (
        settings.server.host != "127.0.0.1"
        or storage is None
        or storage.directory != "files"
        or (config.parent / "files").exists()
        or (config.parent / "files").is_symlink()
    ):
        raise ValueError("need a fresh isolated fixture")
    dsn = storage.dsn.get_secret_value()
    params = {k: str(v) for k, v in conninfo_to_dict(dsn).items()}
    if (
        set(params) != {"host", "user", "port", "dbname"}
        or params["user"] != "postgres"
        or params["port"] != "5432"
    ):
        raise ValueError("expected local test DSN only")
    socket = Path(params["host"])
    if (
        not socket.is_absolute()
        or socket.resolve().parent != config.parent
        or "," in str(socket)
        or not (socket / ".s.PGSQL.5432").is_socket()
        or not params["dbname"].startswith("eupho_test_")
    ):
        raise ValueError("test database outside fixture")
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        if conn.execute("SHOW cluster_name").fetchone() != ("eupho_integration",):
            raise ValueError("expected isolated PostgreSQL")
    db = open_database(storage, config.parent, initialize=True)
    return db.instance_id


class DatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        socket = os.environ.get("EUPHO_TEST_SOCKET")
        if not socket:
            self.skipTest("用集成测试命令启用独立 PostgreSQL")
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.storage = StorageConfig(
            dsn=SecretStr(new_test_database(Path(socket))), directory="files"
        )
        self.db = open_database(self.storage, self.base, initialize=True)
