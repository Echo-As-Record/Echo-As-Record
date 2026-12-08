"""One-shot helper inside the fresh installer's rootless, networkless container."""

import json
import os
import secrets
import stat
import struct
import sys
from pathlib import Path

APP_DIRS = ("directory", "registry", "resources", "policy", "api-config", "api-run", "bootstrap")


def setup_device(root, origin, generation=None, api_config=None, *, stage_only=False):
    # The rootless creator owns the parents, so the API cannot redirect host bind sources.
    # The worker never sees api-run (which contains the Web API's own listening socket).
    area = root / "device-exchange"
    rpc = root / "mapped/device-rpc"
    projection = root / "mapped/layout-config"
    if stage_only:
        # Migration binds *only* three newly created siblings, never their live parent.
        # Prove all are pristine before writing or chowning anything in any of them.
        for p in (area, rpc, projection):
            s = p.lstat()
            if (s.st_uid, s.st_gid, s.st_mode) != (0, 0, stat.S_IFDIR | 0o700) or any(p.iterdir()):
                raise ValueError("stage mount is not a fresh private directory")
    else:
        area.mkdir(mode=0o700)
        rpc.mkdir(mode=0o700)
    for p in (
        area / "config",
        area / "state",
        area / "materials",
        *((root / "mapped/api-run/device-module",) if not stage_only else ()),
    ):
        p.mkdir(mode=0o700)
        os.chown(p, 10001, 10001)
    os.chown(rpc, 10001, 10001)
    bearer = secrets.token_urlsafe(48)

    def put(path, value):
        with path.open("x") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(value, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchown(stream.fileno(), 10001, 10001)

    if not stage_only:
        put(
            root / "mapped/api-config/device-socket.json",
            {"socket_path": "/ear-c32/device-rpc/worker.sock", "bearer": bearer},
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
    roots = {}
    if generation is not None:
        import tempfile

        # Probe only brand-new anonymous files on the actual prospective filesystems.
        # No real account, old receipt or preexisting material is used as a test target.
        for parent in (area / "state", area / "materials"):
            with tempfile.TemporaryFile(dir=parent) as f:
                os.setxattr(f.fileno(), "user.ear-purge-preflight", b"1")
                if os.getxattr(f.fileno(), "user.ear-purge-preflight") != b"1":
                    raise ValueError("managed purge requires local filesystem user xattrs")
        # The layout helper needs api.json, not the colocated RPC bearer, seal or module intent.
        if not stage_only:
            projection.mkdir(mode=0o700)
        put(projection / "api.json", api_config)
        os.chown(projection, 10001, 10001)
        layout = area / "state/purge-layout.json"
        with layout.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(
                json.dumps({"version": 1, "generation": generation}, separators=(",", ":")).encode(
                    "ascii"
                )
                + b"\n"
            )
            stream.flush()
            os.fchown(stream.fileno(), 10001, 10001)
            os.fsync(stream.fileno())
        for name, path in (
            ("state", area / "state"),
            ("materials", area / "materials"),
            ("layout", layout),
        ):
            i = path.stat()
            roots[name] = [i.st_dev, i.st_ino]
    put(
        area / "config/exchange.json",
        {
            **(
                {"purge_generation": generation, "purge_roots": roots}
                if generation is not None
                else {}
            ),
            "state_dir": "/exchange/state",
            "materials_root": "/exchange/materials",
            "audio_target": "speech",
            "bind": "0.0.0.0:0",
        },
    )


def main():
    os.umask(0o077)
    root = Path("/new")  # Only mounted for this helper, never for the business API.
    if sys.argv[1:] not in (
        [],
        ["account-purge-v1"],
        ["account-purge-earlink-v1"],
        ["device-exchange"],
    ):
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
    cfg = root / "mapped/api-config/api.json"
    with cfg.open("x") as f:
        json.dump(config, f, sort_keys=True)
    os.chown(cfg, 10001, 10001)
    generation = None
    if sys.argv[1:] in (["account-purge-v1"], ["account-purge-earlink-v1"]):
        from ear_api.device_never import initialize

        config_dir, directory = cfg.parent, root / "mapped/directory"
        if sys.argv[1] == "account-purge-v1":
            initialize(config_dir, directory)
        else:
            initialize(config_dir, directory, profile=sys.argv[1])
            generation = json.loads((config_dir / "device-never.json").read_bytes())["generation"]
        for marker in (config_dir / "device-never.json", directory / ".device-never.json"):
            # The bootstrap helper has CHOWN and DAC_OVERRIDE, not FOWNER.
            # Set mode while it still owns the inode, then transfer ownership.
            with marker.open("rb") as stream:
                os.fchmod(stream.fileno(), 0o400)
                os.fchown(stream.fileno(), 10001, 10001)
                os.fsync(stream.fileno())
    if sys.argv[1:] in (["device-exchange"], ["account-purge-earlink-v1"]):
        setup_device(root, config["server"]["external_https_origin"], generation, config)
    entries = ((1, 7, -1), (2, 1, 10001), (4, 0, -1), (16, 1, -1), (32, 0, -1))
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
    os.setxattr(root / "storage-sockets", "system.posix_acl_access", acl)


if __name__ == "__main__":
    main()
