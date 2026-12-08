"""One-shot helper inside the fresh installer's rootless, networkless container."""

import json
import os
import secrets
import struct
import sys
from pathlib import Path

APP_DIRS = ("directory", "registry", "resources", "policy", "api-config", "api-run", "bootstrap")


def setup_device(root, origin):
    # The rootless creator owns the parents, so the API cannot redirect host bind sources.
    # The worker never sees api-run (which contains the Web API's own listening socket).
    area = root / "device-exchange"
    area.mkdir(mode=0o700)
    for p in (
        area / "config",
        area / "state",
        area / "materials",
        root / "mapped/device-rpc",
        root / "mapped/api-run/device-module",
    ):
        p.mkdir(mode=0o700)
        os.chown(p, 10001, 10001)
    bearer = secrets.token_urlsafe(48)

    def put(path, value):
        with path.open("x") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchown(stream.fileno(), 10001, 10001)

    put(
        root / "mapped/api-config/device-socket.json",
        {
            "socket_path": "/ear-c32/device-rpc/worker.sock",
            "bearer": bearer,
        },
    )
    put(
        area / "config/worker.json",
        {
            "socket_path": "/exchange/rpc/worker.sock",
            "bearer": bearer,
            "origin": origin,
            "directory_file": "/exchange/directory/accounts.json",
            "exchange_config": "/exchange/config/exchange.json",
        },
    )
    put(
        area / "config/exchange.json",
        {
            "state_dir": "/exchange/state",
            "materials_root": "/exchange/materials",
            "audio_target": "speech",
            "bind": "0.0.0.0:0",
        },
    )


def main():
    os.umask(0o077)
    root = Path("/new")  # Only mounted for this helper, never for the business API.
    if sys.argv[1:] not in ([], ["account-purge-v1"], ["device-exchange"]):
        raise ValueError("invalid genesis profile")
    config = json.load(sys.stdin)
    # mkdir without exist_ok everywhere: never adopt or reset a partial generation.
    for name in ("mapped", "pg", "storage-sockets"):
        (root / name).mkdir()
    for name in APP_DIRS:
        p = root / "mapped" / name
        p.mkdir()
        os.chown(p, 10001, 10001)
    for name in ("data", "run", "secrets"):
        p = root / "pg" / name
        p.mkdir()
        os.chown(p, 70, 70)
    # Write bootstrap material *before* transferring directory ownership.
    # Rootless container root needs DAC_OVERRIDE on its own user namespace only.
    password = root / "pg/secrets/password"
    with password.open("x") as f:
        f.write(secrets.token_urlsafe(48) + "\n")
    os.chown(password, 70, 70)
    if sys.argv[1:] == ["device-exchange"]:
        setup_device(root, config["server"]["external_https_origin"])
    cfg = root / "mapped/api-config/api.json"
    with cfg.open("x") as f:
        json.dump(config, f, sort_keys=True)
    os.chown(cfg, 10001, 10001)
    if sys.argv[1:] == ["account-purge-v1"]:
        from ear_api.device_never import initialize

        config_dir, directory = cfg.parent, root / "mapped/directory"
        initialize(config_dir, directory)
        for marker in (config_dir / "device-never.json", directory / ".device-never.json"):
            # The bootstrap helper has CHOWN and DAC_OVERRIDE, not FOWNER.
            # Set mode while it still owns the inode, then transfer ownership.
            with marker.open("rb") as stream:
                os.fchmod(stream.fileno(), 0o400)
                os.fchown(stream.fileno(), 10001, 10001)
                os.fsync(stream.fileno())
    entries = ((1, 7, -1), (2, 1, 10001), (4, 0, -1), (16, 1, -1), (32, 0, -1))
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
    os.setxattr(root / "storage-sockets", "system.posix_acl_access", acl)


if __name__ == "__main__":
    main()
