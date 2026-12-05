#!/usr/bin/env python3
"""Refresh only the private clean API/release. Keeps DB/accounts/old services.
No provisioning or network-policy assertion. Run the frozen source copy on Octopus.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import tarfile
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "clean_prepare", Path(__file__).with_name("prepare.py")
)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def refresh(source, *, fixture_ca=None, fixture_hosts=None):
    assert os.getuid() == os.getgid() == 1000
    os.umask(0o077)
    root = p.ROOT
    assert source.is_relative_to(root / "candidate") and source.name == "source"
    prior = json.loads((root / "receipt/prepared.json").read_text())
    binding = json.loads((root / "host/binding.json").read_text())
    assembly = json.loads((root / "host/assembly.json").read_text())
    assert binding["installation_mode"] == "fresh" and binding["api_container_id"] == prior["api"]
    assert all(x.get("extra_argv", [])[:1] != ["existing"] for x in assembly["launches"])
    inventory = json.loads((root / "host/inventory.json").read_text())
    assert inventory["enabled"] is False  # Never turn a preparation hold into admission.
    builder = source / "deploy/account-runtime/build_mapped_bundle.py"
    digest = p.run([p.BUILD_PYTHON, builder, "--repo", source, "--print-source-hash"])
    identity = digest
    if fixture_ca is not None:
        from fixture_bundle import inputs

        cert, hosts = inputs(fixture_ca, fixture_hosts)
        identity = hashlib.sha256(digest.encode() + cert + hosts).hexdigest()
    release = root / ("release-" + identity[:16])
    release.mkdir(mode=0o700)
    rootfs = release / "rootfs"
    build_root = release / "python-base" if fixture_ca is not None else rootfs
    build = json.loads(
        p.run(
            [
                p.BUILD_PYTHON,
                builder,
                "--repo",
                source,
                "--site-packages",
                p.DEPS,
                "--source-sha256",
                digest,
                "--output",
                build_root,
                "--max-mib",
                "256",
            ]
        )
    )
    if fixture_ca is not None:
        from fixture_bundle import build as fixture_build

        build = fixture_build(build_root, rootfs, fixture_ca, fixture_hosts)
    shutil.copytree(
        source, release / "source", ignore=shutil.ignore_patterns("__pycache__", "*.pyc")
    )
    hashes = {}
    for item in sorted((release / "source").rglob("*")):
        assert not item.is_symlink()
        if item.is_file():
            hashes[str(item.relative_to(release / "source"))] = hashlib.sha256(
                item.read_bytes()
            ).hexdigest()
            item.chmod(0o444)
        elif item.is_dir():
            item.chmod(0o555)
    (release / "source").chmod(0o555)
    p.write(release / "source-manifest.json", hashes, 0o444)
    p.write(release / "build.json", build, 0o444)
    archive = release / "api-rootfs.tar"
    with tarfile.open(archive, "w") as tar:
        for name in ("usr", "opt", "etc"):
            tar.add(rootfs / name, arcname=name)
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
            tar.addfile(entry)
        for name, mode in [("tmp", 0o1777), ("proc", 0o555), ("dev", 0o755)]:
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            entry.mode = mode
            tar.addfile(entry)
    archive.chmod(0o600)
    image = p.run([*p.DOCKER, "import", archive, "ear-c32-clean:" + identity[:16]])
    mounts = [
        (x["target"].removeprefix("/ear-c32/"), Path(x["source"]), x["read_only"])
        for x in binding["api_binds"]
    ]
    args = p.api_argv(image, mounts)
    args[args.index("--name") + 1] = "ear-c32-clean-api-" + identity[:16]
    api = p.run(args)  # Created, not started; old private API still serves until metadata sealed.
    for name, doc in [
        ("previous-prepared", prior),
        ("previous-binding", binding),
        ("previous-assembly", assembly),
    ]:
        p.write(release / (name + ".json"), doc)
    binding.update(api_container_id=api, api_image_id=image)
    assembly.update(
        host_python=str(rootfs / "usr/bin/python3"),
        host_script=str(release / "source/deploy/account-runtime/octopus_mapped_launcher.py"),
        rootfs=str(rootfs),
        rootfs_pin=p.pin(rootfs, True),
        trusted_network_no_docker=False,
    )
    updated = {
        **prior,
        "source_sha256": digest,
        "release": str(release),
        "image": image,
        "api": api,
        "api_started": False,
        "network_policy_verified": False,
        "previous_private_api": prior["api"],
    }

    def replace(path, value):
        temp = path.with_name(path.name + ".refresh")
        p.write(temp, value)
        os.replace(temp, path)

    # Metadata, commands and image are fixed BEFORE the new API is started.
    replace(root / "host/binding.json", binding)
    replace(root / "host/assembly.json", assembly)
    replace(root / "receipt/prepared.json", updated)
    command = (
        f"{rootfs}/usr/bin/python3 -E -s -B "
        f"{release}/source/deploy/account-runtime/octopus_mapped_runtime.py "
        f"--installation-mode fresh --mapped --config {root}/host/inventory.json "
        f"--assembly {root}/host/assembly.json --binding {root}/host/binding.json "
        f"--slot-directory {root}/host/slot --provision-only --once\n"
    )
    replace(root / "runtime-command.txt", command)
    replace(
        root / "start-private-api.sh",
        f"#!/bin/sh\nset -eu\nexec {p.DOCKER[0]} --config /proc/self/fd "
        f"--host unix:///run/user/1000/docker.sock start {api}\n",
    )
    (root / "start-private-api.sh").chmod(0o700)
    # Strict prior ID/name check: only the user-authorized private clean API may stop.
    name = json.loads(p.run([*p.DOCKER, "inspect", "--format", "{{json .Name}}", prior["api"]]))
    assert name == "/ear-c32-clean-api" or name.startswith("/ear-c32-clean-api-")
    p.run([*p.DOCKER, "stop", prior["api"]])
    p.run([*p.DOCKER, "start", api])
    updated["api_started"] = True
    replace(root / "receipt/prepared.json", updated)
    print(
        json.dumps(
            {
                "source_sha256": digest,
                "release": str(release),
                "image": image,
                "api": api,
                "scope": "private-api-only",
                "runtime_enabled": False,
                "network_policy_verified": False,
            }
        )
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path)
    ap.add_argument("--fixture-ca", type=Path)
    ap.add_argument("--fixture-hosts", type=Path)
    args = ap.parse_args()
    if (args.fixture_ca is None) != (args.fixture_hosts is None):
        ap.error("fixture CA and static hosts must be supplied together")
    refresh(
        args.source.resolve(strict=True),
        fixture_ca=args.fixture_ca,
        fixture_hosts=args.fixture_hosts,
    )
