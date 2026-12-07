#!/usr/bin/env python3
"""One-shot private clean candidate preparation. Never publishes an HTTP port.
Run as host 1000 with explicit sudo for NEW mapped-owned directories only.
Source is staged before invocation; no downloads, production reads, cutover or retries.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import socket
import subprocess
import tarfile
from pathlib import Path

ROOT = Path("/home/aytony/ear-c32-clean")
DOCKER = [
    "/home/aytony/.local/state/ear-octopus-parallel/bin/docker",
    "--config",
    "/proc/self/fd",
    "--host",
    "unix:///run/user/1000/docker.sock",
]
PG = "sha256:b0f9560a2de083e2cc7382e75f808c7381a32852a7ec49117deedb300e552b24"
NATS = "sha256:e4bf19f15fd3218814a4e3c9e0064e1334bd8aa20d5984b9f1a0afd084f8cc00"
DEPS = Path("/var/tmp/ear-python-exec.X6vGMTjv/deps")
BUILD_PYTHON = "/home/aytony/octopus/octopus/.venv/bin/python"
API_CONFIG = "/ear-c32/api-config/api.json"
API_CODE = (
    "from ear_api.cli import _load_config; from ear_api.multiuser "
    "import MultiuserSettings,create_multiuser_app; import uvicorn; "
    "s=MultiuserSettings.model_validate(_load_config('/ear-c32/api-config/api.json'));"
    " "
    "uvicorn.run(create_multiuser_app(s),uds='/ear-c32/api-run/api.sock',access_log=False,log_level='warning',proxy_headers=False,ws='none')"
)


def run(argv, *, data=None):
    p = subprocess.run(
        [str(x) for x in argv],
        input=data,
        capture_output=True,
        check=False,
    )
    if p.returncode:
        # Never print config or command stderr: subprocesses can report credentials.
        (ROOT / "receipt/last-command.stderr").write_bytes(p.stderr)
        (ROOT / "receipt/last-command.stderr").chmod(0o600)
        raise RuntimeError(
            f"command failed: {Path(str(argv[0])).name}, exit={p.returncode}; private receipt"
        )
    return p.stdout.decode().strip()


def write(path, value, mode=0o600):
    data = value if isinstance(value, str) else json.dumps(value, sort_keys=True, indent=2) + "\n"
    with path.open("x") as f:
        f.write(data)
    path.chmod(mode)


def private_dir(path, uid=1000, mode=0o700):
    path.mkdir(mode=mode)
    path.chmod(mode)
    if uid != 1000:
        run(["sudo", "-n", "chown", f"{uid}:{uid}", path])


def pin(path, immutable=False):
    s = path.stat()
    return dict(
        dev=s.st_dev,
        ino=s.st_ino,
        uid=s.st_uid,
        gid=s.st_gid,
        mode=s.st_mode,
        mtime_ns=s.st_mtime_ns if immutable else None,
        ctime_ns=s.st_ctime_ns if immutable else None,
        size=s.st_size if immutable else None,
    )


def bind(source, name, ro):
    return dict(source=str(source), target="/ear-c32/" + name, pin=pin(source), read_only=ro)


def api_argv(image, mounts):
    args = [
        *DOCKER,
        "create",
        "--pull=never",
        "--name",
        "ear-c32-clean-api",
        "--network=none",
        "--user=10001:10001",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--read-only",
        "--memory=384m",
        "--pids-limit=96",
        "--log-driver=none",
        "--label=ear.c32.clean=true",
    ]
    for name, source, ro in mounts:
        args += [
            "--mount",
            f"type=bind,src={source},dst=/ear-c32/{name}" + (",readonly" if ro else ""),
        ]
    return [
        *args,
        image,
        "/usr/bin/python3",
        "-I",
        "-B",
        "-c",
        API_CODE,
        "serve-multiuser",
        "--config",
        API_CONFIG,
    ]


def prepare():
    assert os.getuid() == os.getgid() == 1000
    os.umask(0o077)
    source = ROOT / "candidate/source"
    builder = source / "deploy/account-runtime/build_mapped_bundle.py"
    digest = run([BUILD_PYTHON, builder, "--repo", source, "--print-source-hash"])
    release = ROOT / ("release-" + digest[:16])
    private_dir(release)
    rootfs = release / "rootfs"
    result = run(
        [
            BUILD_PYTHON,
            builder,
            "--repo",
            source,
            "--site-packages",
            DEPS,
            "--source-sha256",
            digest,
            "--output",
            rootfs,
            "--max-mib",
            "256",
        ]
    )
    write(ROOT / "receipt/build.json", json.loads(result))
    # Snapshot host scripts too: rootfs builder does not include the supervisor.
    run(["cp", "-a", source, release / "source"])
    for p in (release / "source").rglob("*"):
        if p.is_file():
            p.chmod(0o444)
        elif p.is_dir():
            p.chmod(0o555)
    (release / "source").chmod(0o555)
    source_hashes = {
        str(p.relative_to(release / "source")): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (release / "source").rglob("*")
        if p.is_file()
    }
    write(release / "source-manifest.json", source_hashes, 0o444)
    image_tar = release / "api-rootfs.tar"
    with tarfile.open(image_tar, "w") as archive:
        for name in ("usr", "opt", "etc"):
            archive.add(rootfs / name, arcname=name)
        for name, target in [
            ("bin", "usr/bin"),
            ("sbin", "usr/sbin"),
            ("lib", "usr/lib"),
            ("lib64", "usr/lib64"),
        ]:
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.SYMTYPE
            entry.linkname = target
            entry.mode = 0o777
            archive.addfile(entry)
        for name, mode in [("tmp", 0o1777), ("proc", 0o555), ("dev", 0o755)]:
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            entry.mode = mode
            archive.addfile(entry)
    image_tar.chmod(0o600)
    image = run([*DOCKER, "import", image_tar, "ear-c32-clean:" + digest[:16]])
    private_dir(ROOT / "host")
    for name in ("lanes", "slot"):
        private_dir(ROOT / "host" / name)
    private_dir(ROOT / "mapped")
    for name in (
        "directory",
        "registry",
        "resources",
        "policy",
        "api-config",
        "api-run",
        "bootstrap",
    ):
        private_dir(ROOT / "mapped" / name, 110000)
    private_dir(ROOT / "storage-sockets", mode=0o710)
    # Exactly the pre-existing SocketSpec ACL contract, no broad access grants.
    import struct

    acl = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", t, p, u)
        for t, p, u in [
            (1, 7, 0xFFFFFFFF),
            (2, 1, 110000),
            (4, 0, 0xFFFFFFFF),
            (16, 1, 0xFFFFFFFF),
            (32, 0, 0xFFFFFFFF),
        ]
    )
    os.setxattr(ROOT / "storage-sockets", "system.posix_acl_access", acl)
    private_dir(ROOT / "postgres-data", 100069)
    private_dir(ROOT / "postgres-secret")
    password = secrets.token_urlsafe(36)
    write(ROOT / "postgres-secret/password", password + "\n")
    run(["sudo", "-n", "chown", "100069:100069", ROOT / "postgres-secret/password"])
    write(
        ROOT / "postgres.env",
        (
            "POSTGRES_PASSWORD_FILE=/run/pg-password\nPOSTGRES_USER=postgres\n"
            "POSTGRES_DB=postgres\nPGDATA=/var/lib/postgresql/data\n"
        ),
    )
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        pg_port = s.getsockname()[1]
    network = run(
        [
            *DOCKER,
            "network",
            "create",
            "--driver=bridge",
            "--ipv4=true",
            "--ipv6=false",
            "--label=ear.c32.clean=true",
            "--opt=com.docker.network.bridge.host_binding_ipv4=127.0.0.1",
            "--opt=com.docker.network.bridge.enable_ip_masquerade=false",
            "ear-c32-clean-db-net",
        ]
    )
    pg_id = run(
        [
            *DOCKER,
            "create",
            "--pull=never",
            "--name",
            "ear-c32-clean-postgres",
            "--network=" + network,
            "--user=70:70",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--tmpfs=/tmp:rw,nosuid,nodev,size=16m",
            "--tmpfs=/var/run/postgresql:rw,nosuid,nodev,size=4m,uid=70,gid=70",
            "--memory=384m",
            "--pids-limit=128",
            "--log-driver=none",
            "--label=ear.c32.clean=true",
            "--env-file",
            ROOT / "postgres.env",
            "--publish",
            f"127.0.0.1:{pg_port}:5432",
            "--mount",
            f"type=bind,src={ROOT}/postgres-data,dst=/var/lib/postgresql/data",
            "--mount",
            f"type=bind,src={ROOT}/postgres-secret/password,dst=/run/pg-password,readonly",
            PG,
        ]
    )
    run([*DOCKER, "start", pg_id])
    py = rootfs / "usr/bin/python3"
    dsn = f"host=127.0.0.1 port={pg_port} dbname=postgres user=postgres password={password}"
    inv = dict(
        account_directory_file=str(ROOT / "mapped/directory/accounts.json"),
        managed_runtime_directory=str(ROOT / "mapped/registry"),
        managed_runtime_resources_directory=str(ROOT / "host/lanes"),
        policy_root=str(ROOT / "mapped/policy"),
        public_origin="http://127.0.0.1:18186",
        postgres_admin_dsn=dsn,
        nats_image=NATS,
        approved_model_base_urls=["https://synthetic.invalid/v1"],
        recording=dict(
            adapter_version="ear-native/0.1.0+synthetic",
            launcher_argv=["/opt/ear-c32/offline/recognize"],
            ffmpeg_path="/opt/ear-c32/offline/ffmpeg",
            ffprobe_path="/opt/ear-c32/offline/ffprobe",
        ),
        max_lanes=8,
        nats_docker_mode="octopus-rootless",
        storage_socket_root=str(ROOT / "storage-sockets"),
        api_host_uid=110000,
    )
    # Prepared only: the operator must first resolve/verify the runtime blockers.
    write(ROOT / "host/inventory.json", dict(version=1, enabled=False, inventory=inv))
    config = dict(
        mode="production",
        managed_accounts_only=True,
        accounts=[],
        server=dict(public_origin=inv["public_origin"]),
        account_directory_file="/ear-c32/directory/accounts.json",
        managed_runtime_directory="/ear-c32/registry",
        managed_runtime_resources_directory="/ear-c32/resources",
        managed_storage_socket_directory="/ear-c32/storage-sockets",
        account_module_settings_directory="/ear-c32/policy",
        approved_model_base_urls=inv["approved_model_base_urls"],
    )
    config_raw = json.dumps(config, sort_keys=True) + "\n"
    tmp = ROOT / "receipt/api.config.staging.json"
    write(tmp, config_raw)
    run(
        [
            "sudo",
            "-n",
            "install",
            "-o",
            "110000",
            "-g",
            "110000",
            "-m",
            "600",
            tmp,
            ROOT / "mapped/api-config/api.json",
        ]
    )
    bootstrap = (
        "from pathlib import Path; import json,os; from "
        "ear_api.account_directory import AccountDirectory; "
        "os.umask(0o077); "
        "a=AccountDirectory(Path('/ear-c32/directory/accounts.json')).bootstrap(subject='owner');"
        " p=Path('/ear-c32/bootstrap/owner.json'); "
        "p.write_text(json.dumps({'subject':a.account.subject,'credential':a.credential.get_secret_value()}));"
        " p.chmod(0o600)"
    )
    # Bootstrap writes its credential ONLY to a non-API-mounted private directory.
    run(
        [
            *DOCKER,
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--user=10001:10001",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--mount",
            f"type=bind,src={ROOT}/mapped/directory,dst=/ear-c32/directory",
            "--mount",
            f"type=bind,src={ROOT}/mapped/bootstrap,dst=/ear-c32/bootstrap",
            image,
            "/usr/bin/python3",
            "-I",
            "-B",
            "-c",
            bootstrap,
        ]
    )
    mounts = [
        (n, ROOT / "mapped" / n, n == "api-config")
        for n in ("directory", "registry", "resources", "policy", "api-config", "api-run")
    ]
    mounts.append(("storage-sockets", ROOT / "storage-sockets", True))
    api_id = run(api_argv(image, mounts))
    binds = [
        dict(
            source=str(p),
            target="/ear-c32/" + n,
            device=p.stat().st_dev,
            inode=p.stat().st_ino,
            uid=p.stat().st_uid,
            gid=p.stat().st_gid,
            mode=p.stat().st_mode,
            read_only=ro,
        )
        for n, p, ro in mounts
    ]
    # SmokeLock remains production-owned; read metadata only, never acquire/reset it here.
    smoke = Path("/home/aytony/.ear-octopus-parallel/fresh/.offline-gpu-smoke.lock").stat()
    write(
        ROOT / "host/binding.json",
        dict(
            version=1,
            installation_mode="fresh",
            api_container_id=api_id,
            api_image_id=image,
            api_executable="/usr/bin/python3",
            api_argv=["-I", "-B", "-c", API_CODE, "serve-multiuser", "--config", API_CONFIG],
            api_python="/usr/bin/python3",
            api_config_sha256=hashlib.sha256(config_raw.encode()).hexdigest(),
            api_binds=binds,
            resource_root=str(ROOT / "mapped/resources"),
            smoke_device=smoke.st_dev,
            smoke_inode=smoke.st_ino,
        ),
    )
    specs = [
        dict(
            operation="directory",
            subject=None,
            extra_argv=[],
            entrypoint="/opt/ear-c32/managed_directory_worker.py",
            arguments=["/ear-c32/directory/accounts.json"],
            binds=[bind(ROOT / "mapped/directory", "directory", False)],
        )
    ]
    for op in ("prepare", "verify", "publish", "purge"):
        writable = (
            {"registry", "resources", "policy", "materials"}
            if op == "purge"
            else {"directory", "registry", "resources"}
        )
        specs.append(
            dict(
                operation="layout",
                subject=None,
                extra_argv=[op, API_CONFIG],
                entrypoint="/opt/ear-c32/mapped_lane_layout.py",
                arguments=[op, API_CONFIG],
                binds=[bind(p, n, n not in writable) for n, p, ro in mounts if n != "api-run"],
            )
        )
    for op in ("service_prepare", "service_verify"):
        specs.append(
            dict(
                operation=op,
                subject=None,
                extra_argv=[],
                entrypoint="/opt/ear-c32/octopus_mapped_worker.py",
                arguments=[],
                binds=[
                    bind(ROOT / "mapped" / n, n, n != "resources" or op != "service_prepare")
                    for n in ("directory", "registry", "resources", "policy")
                ],
            )
        )
    net = Path("/proc/self/ns/net").stat()
    assembly = dict(
        version=1,
        host_python=str(py),
        host_script=str(release / "source/deploy/account-runtime/octopus_mapped_launcher.py"),
        rootfs=str(rootfs),
        rootfs_pin=pin(rootfs, True),
        runtime_python="/usr/bin/python3",
        network_dev=net.st_dev,
        network_ino=net.st_ino,
        trusted_rootfs_immutable=True,
        trusted_network_no_docker=False,
        launches=specs,
    )
    write(ROOT / "host/assembly.json", assembly)
    write(
        ROOT / "receipt/prepared.json",
        dict(
            source_sha256=digest,
            release=str(release),
            image=image,
            postgres=pg_id,
            postgres_port=pg_port,
            api=api_id,
            api_started=False,
            network_policy_verified=False,
        ),
    )
    run(
        [
            py,
            "-I",
            "-B",
            "-c",
            (
                "import sys; sys.path.insert(0,sys.argv[1]); from fair_slot import"
                " FairSlot; from pathlib import Path; "
                "FairSlot(Path(sys.argv[2]),()).initialize()"
            ),
            release / "source/deploy/account-runtime",
            ROOT / "host/slot",
        ]
    )
    write(
        ROOT / "start-private-api.sh",
        f"#!/bin/sh\nset -eu\nexec {DOCKER[0]} --config /proc/self/fd "
        f"--host unix:///run/user/1000/docker.sock start {api_id}\n",
        0o700,
    )
    write(
        ROOT / "runtime-command.txt",
        f"{py} -E -s -B {release}/source/deploy/account-runtime/octopus_mapped_runtime.py "
        f"--installation-mode fresh --mapped --config {ROOT}/host/inventory.json "
        f"--assembly {ROOT}/host/assembly.json --binding {ROOT}/host/binding.json "
        f"--slot-directory {ROOT}/host/slot --serve\n",
    )
    print(
        json.dumps(
            {
                "status": "prepared",
                "release": str(release),
                "source_sha256": digest,
                "api": "created-not-started",
                "postgres_port": pg_port,
            }
        )
    )


if __name__ == "__main__":
    prepare()
