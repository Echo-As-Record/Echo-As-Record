"""只在新建、独立、回环测试环境中初始化一次标准服务验收包，不接管现有实例。"""

import argparse
import os
from pathlib import Path
from uuid import UUID

import psycopg
from psycopg.conninfo import conninfo_to_dict

from src.ear_core.config import load_config
from src.ear_core.database import open_database
from tools.tenon_packages import build


def prepare(config: Path, output: Path) -> UUID:
    if (
        os.getuid() == 0
        or not __debug__
        or not config.is_absolute()
        or not output.is_absolute()
    ):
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
        or output.exists()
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
        or (
            params["dbname"] != "package_test"
            and not params["dbname"].startswith("ear_test_")
        )
    ):
        raise ValueError("test database outside fixture")
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        if conn.execute("SHOW cluster_name").fetchone() != ("ear_integration",):
            raise ValueError("expected isolated PostgreSQL")
    build(output)
    db = open_database(storage, config.parent, initialize=True)
    return db.instance_id


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(prepare(args.config, args.output))
