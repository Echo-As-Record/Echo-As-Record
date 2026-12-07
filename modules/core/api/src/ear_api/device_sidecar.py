"""Run networked EarLink behind the managed API's private Unix RPC boundary."""

from __future__ import annotations

import argparse
import os
import socket
import stat
from pathlib import Path

import uvicorn
from pydantic import BaseModel, ConfigDict, SecretStr

from ear_api.account_directory import AccountDirectory
from ear_api.cli import _load_config
from ear_api.device_config import configured_sidecar
from ear_api.device_socket import socket_app


class SidecarConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    socket_path: Path
    bearer: SecretStr
    origin: str
    directory_file: Path
    exchange_config: Path


def run(path: str) -> None:
    settings = SidecarConfig.model_validate(_load_config(path))
    endpoint = settings.socket_path
    if not endpoint.is_absolute() or endpoint.parent.resolve(strict=True) != endpoint.parent:
        raise ValueError("physical private socket parent is required")
    directory = endpoint.parent.stat()
    if directory.st_uid != os.geteuid() or stat.S_IMODE(directory.st_mode) != 0o700:
        raise ValueError("socket directory must be private and owned by the service")
    exchange, retention = configured_sidecar(
        str(settings.exchange_config),
        origin=settings.origin,
        directory=AccountDirectory(settings.directory_file),
    )
    assert retention is not None
    app = socket_app(
        exchange, bearer=settings.bearer, retention=retention, drain_retention=retention.drain
    )
    config = uvicorn.Config(
        app, ws="none", lifespan="on", proxy_headers=False, access_log=False, log_level="warning"
    )
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # Fail closed if anything already owns this name; do not unlink a stale or foreign path.
        old_mask = os.umask(0o177)
        try:
            listener.bind(str(endpoint))
        finally:
            os.umask(old_mask)
        created = endpoint.lstat()
        try:
            if stat.S_IMODE(created.st_mode) != 0o600 or not stat.S_ISSOCK(created.st_mode):
                raise ValueError("socket was not created privately")
            listener.listen(64)
            uvicorn.Server(config).run(sockets=[listener])
        finally:
            try:
                current = endpoint.lstat()
                if (
                    (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino)
                    and stat.S_ISSOCK(current.st_mode)
                    and endpoint.resolve(strict=True) == endpoint
                ):
                    endpoint.unlink()
            except FileNotFoundError:
                pass


def main() -> None:
    parser = argparse.ArgumentParser(prog="ear-api-device-sidecar")
    parser.add_argument("config", help="Protected sidecar JSON path")
    try:
        run(parser.parse_args().config)
    except (OSError, TypeError, RuntimeError, ValueError):
        raise SystemExit("device sidecar startup failed") from None


if __name__ == "__main__":
    main()
