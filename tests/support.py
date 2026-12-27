"""数据库测试只连接显式指定的本地临时集群，每个用例单独建库。"""

import os
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from src.eupho_core.auth import User, build_auth_router, initialize_admin, prepare_admin
from src.eupho_core.common import API_PREFIX
from src.eupho_core.config import StorageConfig
from src.eupho_core.database import Database, open_database
from src.eupho_core.http.errors import EuphoAPI, register_error_handlers
from src.eupho_core.http.limits import RequestLimits
from src.eupho_core.server import create_app

# 无存储模式仅用于 HTTP 与 OpenAPI 契约测试，运行包不导出 ASGI 应用。
app = create_app(None)


def enable_registration(db: Database) -> None:
    with db.connect() as conn:
        conn.execute(
            "UPDATE admin_settings SET registration_enabled=true WHERE singleton"
        )


def create_admin(db: Database, username: str, password: str) -> User:
    prepared = prepare_admin(username, password)
    with db.connect() as conn:
        return initialize_admin(conn, *prepared)


def auth_app(db: Database) -> EuphoAPI:
    """供独立装配处理器路由的测试复用正式的认证和请求快照。"""
    service = EuphoAPI()
    service.state.database = db
    service.add_middleware(RequestLimits, db=db)
    register_error_handlers(service)
    service.include_router(build_auth_router(), prefix=API_PREFIX)
    return service


@contextmanager
def temporary_database(socket: Path) -> Generator[str]:
    if not socket.is_absolute() or not (socket / ".s.PGSQL.5432").is_socket():
        raise ValueError("需要临时 PostgreSQL 的绝对套接字目录")
    dsn = make_conninfo(host=str(socket), user="postgres", dbname="postgres", port=5432)
    name = "eupho_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        if conn.execute("SHOW cluster_name").fetchone() != ("eupho_integration",):
            raise ValueError("拒绝连接非测试集群")
        conn.execute(
            sql.SQL("CREATE DATABASE {} OWNER eupho").format(sql.Identifier(name))
        )
        # 只回收本次创建的库；不积攒整套用例的文件，也不强制踢掉未释放的连接。
        try:
            yield make_conninfo(dsn, dbname=name, user="eupho")
        finally:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


class DatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        socket = os.environ.get("EUPHO_TEST_SOCKET")
        if not socket:
            self.skipTest("用集成测试命令启用独立 PostgreSQL")
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self._socket = Path(socket)
        self.storage = self.new_storage("files")
        self.db = open_database(self.storage, self.base, initialize=True)

    def new_storage(self, directory: str) -> StorageConfig:
        dsn = self.enterContext(temporary_database(self._socket))
        return StorageConfig(dsn=SecretStr(dsn), directory=directory)
