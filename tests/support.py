"""数据库测试只连接显式指定的本地临时集群，每个用例单独建库。"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from src.ear_core.config import StorageConfig
from src.ear_core.database import open_database


def new_test_database(socket: Path) -> str:
    if not socket.is_absolute() or not (socket / ".s.PGSQL.5432").is_socket():
        raise ValueError("需要临时 PostgreSQL 的绝对套接字目录")
    dsn = make_conninfo(host=str(socket), user="postgres", dbname="postgres", port=5432)
    name = "ear_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute("SHOW cluster_name").fetchone() != ("ear_integration",):
            raise ValueError("拒绝连接非测试集群")
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return make_conninfo(dsn, dbname=name)


class DatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        socket = os.environ.get("EAR_TEST_SOCKET")
        if not socket:
            self.skipTest("用集成测试命令启用独立 PostgreSQL")
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.storage = StorageConfig(
            dsn=SecretStr(new_test_database(Path(socket))), directory="files"
        )
        self.db = open_database(self.storage, self.base, initialize=True)
