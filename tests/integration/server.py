"""在仅监听私有 Unix Socket 的临时集群上运行全套测试。"""

import os
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
import psycopg
from psycopg.conninfo import make_conninfo

from src.eupho_core.cluster import initdb, postgres_server
from src.eupho_core.common import API_PREFIX
from src.eupho_core.modules.models import Object
from src.eupho_core.pg_tools import prepare_postgres
from tests.integration.source import ROOT_DIR, seed_postgres


def module(client: httpx2.Client, module_id: str) -> Object:
    entries = client.get(f"{API_PREFIX}/modules").raise_for_status().json()["modules"]
    return next(entry for entry in entries if entry["id"] == module_id)


def processor_access(client: httpx2.Client, processor: str, enabled: bool) -> Object:
    if enabled:
        entry = module(client, processor)
        assert entry["role"] == "processor"
        return (
            client.put(
                f"{API_PREFIX}/users/me/module-grants/{processor}",
                json={
                    "base_policy_revision": entry["policy_revision"],
                    "confirm_inputs": True,
                },
            )
            .raise_for_status()
            .json()
        )
    url = f"{API_PREFIX}/users/me/module-grants"
    grants = client.get(url).raise_for_status().json()["grants"]
    grant = next(g for g in grants if g["id"] == processor and g["role"] == "processor")
    client.delete(
        f"{url}/{processor}", params={"base_policy_revision": grant["policy_revision"]}
    ).raise_for_status()
    return {}


@contextmanager
def postgres() -> Generator[Path]:
    """只在本次新建的目录内建库，退出前等待数据库进程停止。"""
    if os.geteuid() == 0:
        raise RuntimeError("请使用非 root 账号运行 PostgreSQL 验收")
    # 每个用例都独立建库，不把整个集群放进容量有限的 /tmp 内存盘。
    with TemporaryDirectory(prefix="eupho-pg-", dir="/var/tmp") as tmp:
        root = Path(tmp)
        cache, pg, socket = root / "cache", root / "postgres", root / "socket"
        cache.mkdir(mode=0o700)
        socket.mkdir(mode=0o700)
        if seed := os.environ.get("EUPHO_TEST_SEED"):
            seed_postgres(Path(seed).resolve(strict=True), cache)
        binary = prepare_postgres(cache)
        initdb(binary, pg)
        with (pg / "postgresql.conf").open("a") as config:
            config.write("\ncluster_name = 'eupho_integration'\n")
        hba = socket / "pg_hba.conf"
        hba.write_text("local postgres postgres trust\nlocal all eupho trust\n")
        admin = make_conninfo(
            host=str(socket), port=5432, dbname="postgres", user="postgres"
        )
        with postgres_server(binary, pg, hba, admin):
            with psycopg.connect(admin) as conn:
                conn.execute(
                    "CREATE ROLE eupho LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE"
                )
            yield socket


def main() -> None:
    if not __debug__:
        raise RuntimeError("运行验收时不可关闭断言")
    with postgres() as socket:
        subprocess.run(
            [sys.executable, "-m", "unittest", "-v"],
            cwd=ROOT_DIR,
            env={**os.environ, "EUPHO_TEST_SOCKET": str(socket)},
            check=True,
        )


if __name__ == "__main__":
    main()
