"""模块私有 PostgreSQL：仅使用 Tenon 分配的资源，不发现或接管系统服务。"""

import fcntl
import os
import signal
import subprocess
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from .auth import prepare_admin
from .config import Config, StorageConfig
from .database import INSTANCE_MARKER, Database, open_database, sync_directory
from .pg_tools import prepare_postgres


def _directory(value: object) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("Tenon 未交付绝对目录")
    path = Path(value)
    if (
        not path.is_dir()
        or path.resolve() != path
        or path.stat().st_uid != os.geteuid()
    ):
        raise ValueError("Tenon 资源目录无效")
    return path


def _fresh(data: Path) -> bool:
    if not any(data.iterdir()):
        return True
    pg = data / "postgres"
    originals = data / "originals"
    for path in (pg, originals, pg / "PG_VERSION", originals / INSTANCE_MARKER):
        if path.is_symlink() or not path.exists():
            raise ValueError("持久存储缺失或异常，不重新初始化")
    if (pg / "PG_VERSION").read_bytes() != b"17\n":
        raise ValueError("不兼容的 PostgreSQL 集群版本")
    return False


def _ready(process: subprocess.Popen[bytes], dsn: str) -> None:
    deadline = time.monotonic() + 60
    while process.poll() is None and time.monotonic() < deadline:
        try:
            with psycopg.connect(dsn, connect_timeout=2):
                return
        except psycopg.OperationalError:
            time.sleep(0.05)
    raise RuntimeError("模块私有 PostgreSQL 未就绪")


def _stop(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.send_signal(signal.SIGINT)  # PostgreSQL fast shutdown
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.send_signal(signal.SIGQUIT)
            process.wait(timeout=2)
            raise RuntimeError("PostgreSQL 未能正常关闭") from None
    if process.returncode != 0:
        raise RuntimeError("PostgreSQL 异常退出")


class Cluster:
    def __init__(self, resources: dict[str, object]):
        self.data = _directory(resources["data"])
        self.cache = _directory(resources["cache"])
        self.runtime = _directory(resources["runtime"])
        if (
            self.cache != Path(os.environ["TENON_MODULE_CACHE"])
            or len({self.data, self.cache, self.runtime}) != 3
        ):
            raise ValueError("模块资源不匹配")
        if len(os.fsencode(self.runtime / ".s.PGSQL.5432")) >= 108 or any(
            ch in str(self.runtime) for ch in ',"'
        ):
            raise ValueError("Tenon 运行路径不适用于 PostgreSQL 本地套接字")
        self.process: subprocess.Popen[bytes] | None = None

    def check(self) -> None:
        if self.process is None or self.process.poll() is not None:
            raise RuntimeError("模块私有 PostgreSQL 已退出")

    @contextmanager
    def open(self, settings: dict[str, object]) -> Generator[tuple[Config, Database]]:
        # 锁目录本身，不在尚未验证的空目录里创建文件。PG 自身仍有集群锁。
        fd = os.open(self.data, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fresh = _fresh(self.data)
            config = Config.for_start(settings, fresh=fresh)
            admin = None
            if initial := config.initial_admin:
                admin = prepare_admin(
                    initial.username, initial.password.get_secret_value()
                )
            settings.pop("initial_admin", None)
            config = Config(server=config.server)
            del initial
            binary = prepare_postgres(self.cache)
            pg = self.data / "postgres"
            env = {"LC_ALL": "C", "PATH": "/usr/bin:/bin", "TZ": "UTC"}
            if fresh:
                subprocess.run(
                    [
                        binary / "initdb",
                        "-D",
                        pg,
                        "-U",
                        "postgres",
                        "-E",
                        "UTF8",
                        "--no-locale",
                        "--auth-local=trust",
                        "--auth-host=reject",
                    ],
                    check=True,
                    timeout=90,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
                sync_directory(self.data)
            # 仅这个 0700 的运行目录提供套接字。创建业务库后撤去引导角色入口。
            hba = self.runtime / "pg_hba.conf"
            rule = "local eupho eupho trust\n"
            with hba.open("x") as out:
                out.write(rule + ("local postgres postgres trust\n" if fresh else ""))
            dsn = make_conninfo(
                host=str(self.runtime), port=5432, user="eupho", dbname="eupho"
            )
            self.process = subprocess.Popen(
                [
                    binary / "postgres",
                    "-D",
                    pg,
                    "-h",
                    "",
                    "-k",
                    str(self.runtime),
                    "-p",
                    "5432",
                    "-c",
                    f"hba_file={hba}",
                    "-c",
                    "unix_socket_permissions=0700",
                    "-c",
                    "log_min_error_statement=panic",
                    "-c",
                    "log_parameter_max_length_on_error=0",
                    "-c",
                    "log_min_messages=panic",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
            )
            try:
                if fresh:
                    setup = make_conninfo(dsn, user="postgres", dbname="postgres")
                    _ready(self.process, setup)
                    with psycopg.connect(
                        setup, autocommit=True, connect_timeout=3
                    ) as conn:
                        conn.execute(
                            "CREATE ROLE eupho LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE"
                        )
                        conn.execute("CREATE DATABASE eupho OWNER eupho")
                        hba.write_text(rule)
                        conn.execute("SELECT pg_reload_conf()")
                else:
                    _ready(self.process, dsn)
                storage = StorageConfig(dsn=SecretStr(dsn), directory="originals")
                db = open_database(
                    storage, self.data, initialize=fresh, admin=admin, managed=True
                )
                yield config, db
            finally:
                _stop(self.process)
        finally:
            os.close(fd)
