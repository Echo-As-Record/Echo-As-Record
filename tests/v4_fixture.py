"""仅在独立测试集群重建升级前的库。冻结旧表，不复用已切换的初始化入口。"""

import os
import secrets
import unittest
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import LiteralString, cast
from uuid import uuid7

import psycopg
from psycopg.rows import DictRow, dict_row
from pydantic import SecretStr

from src.eupho_core.config import StorageConfig
from src.eupho_core.database import SQL_DIR
from tests.support import new_test_database

V3_PROCESSING: LiteralString = """
CREATE TABLE processor_access (
    user_id bigint NOT NULL REFERENCES users,
    processor text NOT NULL,
    enabled boolean NOT NULL,
    policy_revision uuid NOT NULL,
    PRIMARY KEY (user_id, processor)
);
CREATE TABLE processing_tasks (
    user_id bigint NOT NULL,
    id uuid NOT NULL,
    raw_data_id uuid NOT NULL,
    processor text NOT NULL,
    processor_version text NOT NULL,
    policy_revision uuid NOT NULL,
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued','running','succeeded','failed','cancelled')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claim_id uuid,
    lease_until timestamptz,
    result_count integer CHECK (result_count >= 0),
    failure text,
    created_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    PRIMARY KEY (user_id, id),
    FOREIGN KEY (user_id, processor) REFERENCES processor_access,
    CHECK ((status = 'running') = (claim_id IS NOT NULL)),
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK ((status = 'succeeded') = (result_count IS NOT NULL)),
    CHECK ((status = 'failed') = (failure IS NOT NULL))
);
CREATE UNIQUE INDEX one_active_processing ON processing_tasks (user_id, raw_data_id, processor)
    WHERE status IN ('queued','running');
CREATE INDEX processing_next ON processing_tasks (created_at, id) WHERE status IN ('queued','running');
CREATE INDEX processing_source ON processing_tasks (user_id, raw_data_id, processor, created_at, id);
CREATE TABLE processing_requests (
    user_id bigint NOT NULL,
    request_id uuid NOT NULL,
    processing_id uuid NOT NULL,
    retry boolean NOT NULL,
    policy_revision uuid NOT NULL,
    PRIMARY KEY (user_id, request_id),
    FOREIGN KEY (user_id, processing_id) REFERENCES processing_tasks
);
"""


def create_v4(base: Path) -> StorageConfig:
    socket = os.environ.get("EUPHO_TEST_SOCKET")
    if not socket:
        raise unittest.SkipTest("用集成测试命令启用独立 PostgreSQL")
    storage = StorageConfig(
        dsn=SecretStr(new_test_database(Path(socket))), directory="files"
    )
    directory = base / storage.directory
    directory.mkdir()
    instance = uuid7()
    (directory / ".ear-instance").write_text(str(instance), encoding="ascii")
    with psycopg.connect(storage.dsn.get_secret_value()) as conn:
        # v1 原件与 v2 记录定义未变；处理器及安装表使用切换前的快照。
        for name in ("schema.sql", "records.sql"):
            conn.execute(
                cast(LiteralString, (SQL_DIR / name).read_text(encoding="utf-8"))
            )
        conn.execute(V3_PROCESSING)
        conn.execute(
            cast(LiteralString, (SQL_DIR / "v4_apps.sql").read_text(encoding="utf-8"))
        )
        conn.execute(
            "INSERT INTO ear_instance(schema_version,instance_id,cursor_key) VALUES (4,%s,%s)",
            (instance, secrets.token_bytes(32)),
        )
    return storage


@dataclass(frozen=True)
class V4Database:
    dsn: SecretStr

    @contextmanager
    def connect(self) -> Generator[psycopg.Connection[DictRow]]:
        with psycopg.Connection[DictRow].connect(
            self.dsn.get_secret_value(), row_factory=dict_row
        ) as conn:
            conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            if conn.execute(
                "SELECT schema_version FROM ear_instance WHERE singleton"
            ).fetchone() != {"schema_version": 4}:
                raise ValueError("not a v4 fixture")
            yield conn


class V4DatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.storage = create_v4(self.base)
        self.db = V4Database(self.storage.dsn)
