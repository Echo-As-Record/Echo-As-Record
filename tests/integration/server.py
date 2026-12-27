"""在无网络临时 PostgreSQL 上运行全套测试，每个存储测试用独立数据库。"""

import os
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2

from src.eupho_core.common import API_PREFIX
from src.eupho_core.modules.models import Object

ROOT_DIR = Path(__file__).resolve().parents[2]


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


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, timeout=90).strip()


def wait_postgres(container: str) -> None:
    # 镜像初始化期间也会短暂启动一个临时 postgres。要等入口进程本身切到正式服务。
    probe = [
        "docker",
        "exec",
        container,
        "pg_isready",
        "-q",
        "-h",
        "/socket",
        "-U",
        "postgres",
    ]
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        processes = docker("top", container, "-eo", "pid,comm").splitlines()
        if (
            len(processes) > 1
            and processes[1].split()[-1] == "postgres"
            and subprocess.run(probe, check=False, timeout=5).returncode == 0
        ):
            return
        time.sleep(0.25)
    raise TimeoutError("临时 PostgreSQL 未就绪")


@contextmanager
def postgres(directory: Path) -> Generator[str]:
    # 父目录由 TemporaryDirectory 以 0700 创建；只共享下面的套接字目录，容器不发布端口。
    directory.mkdir()
    directory.chmod(0o777)
    container = docker(
        "run",
        "--rm",
        "-d",
        "--network",
        "none",
        "--label",
        "eupho.test=integration",
        "--mount",
        f"type=bind,src={directory},dst=/socket",
        "-e",
        "POSTGRES_HOST_AUTH_METHOD=trust",
        "postgres:17-alpine",
        "-c",
        "cluster_name=eupho_integration",
        "-c",
        "listen_addresses=",
        "-c",
        "unix_socket_directories=/var/run/postgresql,/socket",
    )
    try:
        wait_postgres(container)
        yield container
    finally:
        docker("stop", container)


def main() -> None:
    if not __debug__:
        raise RuntimeError("运行验收时不可关闭断言")
    with TemporaryDirectory(prefix="eupho-it-", dir="/tmp") as tmp:
        root = Path(tmp)
        directory = root / "socket"
        with postgres(directory):
            subprocess.run(
                [sys.executable, "-m", "unittest", "-v"],
                cwd=ROOT_DIR,
                env={**os.environ, "EUPHO_TEST_SOCKET": str(directory)},
                check=True,
            )


if __name__ == "__main__":
    main()
