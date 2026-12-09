"""Derive held runtime selectors from real live resources; never grant egress or dispatch."""

import hashlib
import json
import os
import socket
from pathlib import Path


def pin(path, sealed=False):
    i = path.stat()
    return dict(
        dev=i.st_dev,
        ino=i.st_ino,
        uid=i.st_uid,
        gid=i.st_gid,
        mode=i.st_mode,
        mtime_ns=i.st_mtime_ns if sealed else None,
        ctime_ns=i.st_ctime_ns if sealed else None,
        size=i.st_size if sealed else None,
    )


def derive(
    root,
    directories,
    api_config,
    digest,
    info,
    fields,
    target,
    *,
    device=False,
    generation=None,
    profile=None,
) -> tuple[dict, dict]:
    release = root / "mapped-release"
    rootfs = release / "rootfs"
    private = root / "private"
    mounts = {n: private / "mapped" / n for n in directories}
    mounts["storage-sockets"] = private / "storage-sockets"

    def binds(names, writable):
        return [
            dict(
                source=str(source),
                target="/ear-c32/" + n,
                pin=pin(source),
                read_only=n not in writable,
            )
            for n in names
            for source in [
                private / "mapped/layout-config"
                if device and generation and n == "api-config"
                else mounts[n]
            ]
        ]

    def launch(operation, script, extra, args, names, writable):
        return dict(
            operation=operation,
            subject=None,
            extra_argv=extra,
            entrypoint="/opt/ear-c32/" + script + ".py",
            arguments=args,
            binds=binds(names, writable),
        )

    launches: list[dict] = [
        launch(
            "directory",
            "managed_directory_worker",
            [],
            ["/ear-c32/directory/accounts.json"],
            ["directory"],
            ["directory"],
        )
    ]
    if generation and profile is None:
        profile = "account-purge-v1"
    if bool(generation) != bool(profile) or (
        profile
        and (
            len(mounts) != 7
            or "api-run" not in mounts
            or profile not in ("account-purge-v1", "account-purge-earlink-v1")
            or device != (profile == "account-purge-earlink-v1")
        )
    ):
        raise ValueError("purge profile requires stock seven API mounts")
    for op in ("prepare", "verify", "publish", *(("purge",) if generation else ())):
        launches.append(
            launch(
                "layout",
                "mapped_lane_layout",
                [op, api_config],
                [op, api_config],
                [n for n in mounts if n != "api-run" or not (generation or device)],
                {"registry", "resources", "policy"}
                if op == "purge"
                else {"directory", "registry", "resources"},
            )
        )
    for op in ("service_prepare", "service_verify"):
        launches.append(
            launch(
                op,
                "octopus_mapped_worker",
                [],
                [],
                ["directory", "registry", "resources", "policy"],
                {"resources"} if op == "service_prepare" else set(),
            )
        )
    net = Path("/proc/self/ns/net").stat()
    assembly = dict(
        version=1,
        host_python=str(rootfs / "usr/bin/python3"),
        host_script=str(release / "source/deploy/account-runtime/octopus_mapped_launcher.py"),
        rootfs=str(rootfs),
        rootfs_pin=pin(rootfs, True),
        runtime_python="/usr/bin/python3",
        network_dev=net.st_dev,
        network_ino=net.st_ino,
        trusted_rootfs_immutable=True,
        trusted_network_no_docker=False,
        launches=launches,
    )
    api_binds = []
    # This API-only client socket must never be handed to account/layout helpers.
    if device:
        mounts["device-rpc"] = private / "mapped/device-rpc"
    for n, p in mounts.items():
        i = p.stat()
        api_binds.append(
            dict(
                source=str(p),
                target="/ear-c32/" + n,
                device=i.st_dev,
                inode=i.st_ino,
                uid=i.st_uid,
                gid=i.st_gid,
                mode=i.st_mode,
                read_only=n in ("api-config", "storage-sockets", "device-rpc"),
            )
        )
    binding = dict(
        version=2,
        installation_mode="fresh",
        api_container_id=info["Id"],
        api_image_id=info["Image"],
        api_executable=info["Path"],
        api_python=info["Path"],
        api_argv=info["Args"],
        api_config_sha256=digest,
        api_binds=api_binds,
        resource_root=str(mounts["resources"]),
        fresh_docker=target,
        **(
            {
                "lifecycle_profile": profile,
                ("device_purge_generation" if device else "device_never_generation"): generation,
            }
            if generation
            else {}
        ),
        **fields,
    )
    return assembly, binding


def prepare_metadata(root, receipt, cfg, cli, docker, core):
    from fresh_docker_target import capture_fresh_docker
    from offline_execution_lock import fresh_lock_fields

    fields = fresh_lock_fields(root / "host", receipt["lock"])
    identity, image = receipt["containers"]["api"]
    site = receipt["site"]
    core.check_live(
        docker,
        site["name"] + "-api",
        identity,
        image,
        site["name"],
        site.get("lifecycle_profile"),
        root if site.get("device_exchange") else None,
    )
    info = json.loads(docker("inspect", "--type=container", identity))[0]
    expected = [*("-I", "-B", "-c", core.SERVE, "serve-multiuser", "--config", core.API_CONFIG)]
    core.require(info["Path"] == core.PY and info["Args"] == expected, "unrecognized API process")
    digest = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    actual = docker(
        "exec",
        identity,
        core.PY,
        "-IB",
        "-c",
        'import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())',
        core.API_CONFIG,
    )
    core.require(actual == digest, "live config mismatch")
    target = capture_fresh_docker(Path(cli), Path(site["docker_socket"]), socket.gethostname())
    core.require(
        target == receipt["docker"]["target"], "Docker target differs from original install"
    )
    generation = None
    if site.get("lifecycle_profile"):
        from lifecycle_profile import verify_genesis

        generation = verify_genesis(root, docker, core, identity)
    assembly, binding = derive(
        root,
        core.DIRS,
        core.API_CONFIG,
        digest,
        info,
        fields,
        target,
        device=site.get("device_exchange", False),
        generation=generation,
        profile=site.get("lifecycle_profile"),
    )
    # Parse binding before saving; an existing differing protected file is never replaced.
    release = root / "mapped-release"
    python = release / "rootfs/usr/bin/python3"
    scripts = release / "source/deploy/account-runtime"
    prelude = "import sys,json;sys.path.insert(0,sys.argv[1]);"
    core.run(
        [
            python,
            "-IB",
            "-c",
            prelude + "from octopus_mapped_runtime import BindingConfig;"
            "BindingConfig.model_validate(json.load(sys.stdin))",
            scripts,
        ],
        data=json.dumps(binding),
    )
    for name, obj in [("assembly.json", assembly), ("binding.json", binding)]:
        p = root / "host" / name
        if os.path.lexists(p):
            core.require(core.read_private(p) == obj, "runtime metadata drift; refusing to repin")
        else:
            core.write_new(p, obj)
    core.run(
        [
            python,
            "-IB",
            "-c",
            prelude + "from pathlib import Path;from octopus_mapped_launcher import load_assembly;"
            "load_assembly(Path(sys.argv[2]))",
            scripts,
            root / "host/assembly.json",
        ]
    )
    return {
        "assembly_selectors": len(assembly["launches"]),
        "api_binding": "pinned",
        "network_admitted": False,
    }
