"""One-shot helper inside the fresh installer's rootless, networkless container."""

import json
import os
import secrets
import struct
import sys
from pathlib import Path

APP_DIRS = ("directory", "registry", "resources", "policy", "api-config", "api-run", "bootstrap")


def main():
    os.umask(0o077)
    root = Path("/new")  # Only mounted for this helper, never for the business API.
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
    cfg = root / "mapped/api-config/api.json"
    with cfg.open("x") as f:
        json.dump(config, f, sort_keys=True)
    os.chown(cfg, 10001, 10001)
    entries = ((1, 7, -1), (2, 1, 10001), (4, 0, -1), (16, 1, -1), (32, 0, -1))
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
    os.setxattr(root / "storage-sockets", "system.posix_acl_access", acl)


if __name__ == "__main__":
    main()
