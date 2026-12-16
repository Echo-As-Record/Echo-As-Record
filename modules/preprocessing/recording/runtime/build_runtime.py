"""Build-time only. Assemble a relocatable, network-free module inside the release."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def check_host(cuda: bool) -> None:
    machine = platform.machine()
    if sys.platform != "linux" or machine not in ("x86_64", "aarch64") or sys.byteorder != "little":
        raise RuntimeError("Linux x86_64 or aarch64 required")
    if cuda and machine != "x86_64":
        raise RuntimeError("ARM64 does not support CUDA")


def check_profile(cuda: bool, restricted: bool, npu: bool) -> None:
    if npu and (cuda or not restricted or platform.machine() != "aarch64"):
        raise ValueError("Ascend requires --restricted on ARM64 without CUDA")
    if restricted and cuda:
        raise ValueError("restricted mode rejects CUDA (use CPU only or ARM64 Ascend)")
    check_host(cuda)


def interpreter(root: Path, *, proxy_source: Path | None = None) -> None:
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError("build with the release Python 3.12")
    base = proxy_source if proxy_source is not None else Path(sys.base_prefix)
    (root / "python/bin").mkdir(parents=True)
    shutil.copy2(base / "bin/python3.12", root / "python/bin/python3.12")
    ignore = ["site-packages", "ensurepip", "__pycache__", "*.pyc", "test"]
    ignore.extend(("ear_native_pack.py", "ear_restricted_apps.py"))
    if proxy_source is not None:
        # Keep the host's administrative helpers out of the relay interpreter.
        ignore.extend(("ear_*", "ear-*"))
    stdlib = Path("lib/python3.12")
    shutil.copytree(base / stdlib, root / "python" / stdlib, ignore=shutil.ignore_patterns(*ignore))
    if proxy_source is not None:
        for name in ("ear_instance.py", "ear-instance.txt"):
            shutil.copy2(base / stdlib / name, root / "python" / stdlib / name)
    for lib in (base / "lib").glob("libpython3.12.so*"):
        shutil.copy2(lib, root / "python/lib" / lib.name)
    if (base / "share/licenses").is_dir():
        shutil.copytree(base / "share/licenses", root / "python/share/licenses")


def jail_libraries(bundle: Path, jail: Path) -> None:
    # Same trusted glibc closure as the account runtime; never its service or credentials.
    source = bundle / "rootfs"
    for name in ("lib", "lib64", "usr/lib"):
        directory = source / name
        if directory.is_dir():
            shutil.copytree(directory, jail / name, symlinks=True)
    loader = (
        "lib64/ld-linux-x86-64.so.2"
        if platform.machine() == "x86_64"
        else "lib/ld-linux-aarch64.so.1"
    )
    if not (jail / loader).is_file():
        raise ValueError("missing restricted runtime loader")
    # The C++ inference wheels additionally link the builder's standard C++ and OpenMP runtimes.
    for soname in ("libstdc++.so.6", "libgomp.so.1", "libmvec.so.1"):
        directory = Path("/usr/lib") / f"{platform.machine()}-linux-gnu"
        path = directory / soname
        if not path.is_file():
            if soname == "libmvec.so.1":
                continue
            raise ValueError(f"missing {soname}")
        dest = jail / "lib" / directory.name / soname
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)


def restricted_cpu_support(jail: Path) -> None:
    # No device nodes or procfs/sysfs mounts. cpuinfo requires a parsable CPU
    # list for ARM QNNPACK. Describe only the two inference threads, never
    # copy the builder's CPU flags, topology or optional ISA capabilities.
    if platform.machine() == "aarch64":
        (jail / "proc").mkdir()
        (jail / "proc/cpuinfo").write_text(
            "".join(f"processor\t: {i}\nCPU architecture: 8\n\n" for i in range(2)),
            encoding="ascii",
        )
        cpus = jail / "sys/devices/system/cpu"
        cpus.mkdir(parents=True)
        for name in ("possible", "present"):
            (cpus / name).write_text("0-1\n", encoding="ascii")
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-O2",
            "-fPIC",
            "-shared",
            "-fno-exceptions",
            "-fno-rtti",
            "-Wl,-z,relro,-z,now,-z,defs",
            HERE / "torch_entropy.cpp",
            "-o",
            jail / "torch_entropy.so",
        ],
        check=True,
    )


def restricted_clients(bundle: Path, root: Path, *, npu: bool = False) -> None:
    jail = bundle / "recording-jail"
    jail_libraries(bundle, jail)
    restricted_cpu_support(jail)
    # The builder runs as a non-root release operator. Pin the same interval into
    # the C entry before inventorying it; runtime clients cannot select a slot.
    spec = (bundle / "python/lib/python3.12/ear-instance.txt").read_text(encoding="ascii")
    profile = importlib.import_module("ear_instance").Instance.parse(spec.removesuffix("\n"))
    if npu:
        for name in ("ascend_engine.py", "ascend_worker.py"):
            shutil.copy2(HERE / name, jail / name)
        subprocess.run(
            ["gcc", "-static", "-O2", HERE / "ascend.c", "-o", jail / "ascend"], check=True
        )
    subprocess.run(
        [
            "gcc",
            *(["-DEAR_ASCEND"] if npu else []),
            "-static",
            "-O2",
            "-DEAR_CHROOT_CPU",
            f"-DEAR_MEDIA_FIRST={profile.tasks.start}",
            HERE / "isolate.c",
            "-o",
            jail / "entry",
        ],
        check=True,
    )
    jail.chmod(0o755)
    (jail / "work").mkdir(mode=0o711)
    raw = inventory(jail)
    (jail / "work").chmod(0o711)
    root.mkdir()
    (root / "jail.json").write_bytes(raw)
    for name in ("broker.py", "proxy.py"):
        shutil.copy2(HERE / name, root / name)
    isolated = root / "isolated"
    isolated.mkdir()
    for name in ("recognize", "ffmpeg", "ffprobe"):
        proxy = isolated / name
        proxy.write_text(
            "#!/bin/sh\nset -eu\nroot=${0%/*}/..\n"
            'exec "$root/../../python/bin/python3.12" -IBS "$root/proxy.py" ' + name + ' "$@"\n'
        )
        proxy.chmod(0o755)


def seal(
    bundle: Path, root: Path, *, cuda: bool, restricted: bool = False, npu: bool = False
) -> None:
    check_profile(cuda, restricted, npu)
    if restricted:
        restricted_clients(bundle, root, npu=npu)
    else:
        native_clients(root)
    raw = inventory(root)
    (root / "inventory.json").write_bytes(raw)
    grant = {
        "accept_new": True,
        "services": {"storage.recording_publish": 1, "material.recording_audio": 1},
        "materials": "if_installed",
        "options": {"sha256": hashlib.sha256(raw).hexdigest(), "cuda": cuda},
    }
    if npu:
        grant["options"]["npu"] = True
    with (bundle / "module-grants.json").open("x") as f:
        json.dump({"version": 2, "modules": {"recording_upload": grant}}, f)


def native_clients(root: Path) -> None:
    isolated = root / "isolated"
    isolated.mkdir()
    subprocess.run(
        ["gcc", "-O2", "-static", HERE / "isolate.c", "-o", isolated / "recognize"], check=True
    )
    for name in ("ffmpeg", "ffprobe"):
        shutil.copy2(isolated / "recognize", isolated / name)


def inventory(root: Path) -> bytes:
    manifest = {}
    # Builders run as root in Docker but the shipped service must not. Only public
    # release assets live here, never credentials, account state or runtime caches.
    root.chmod(0o755)
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("special file in recording release")
        path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o111 else 0o644)
        if path.is_file():
            with path.open("rb") as f:
                manifest[path.relative_to(root).as_posix()] = hashlib.file_digest(
                    f, "sha256"
                ).hexdigest()
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()


def detach(bundle: Path, target: Path, *, restricted: bool) -> None:
    """Split freshly sealed assets in a private build tree, never a live installation.

    Keep both inventories byte-identical. The enclosing release must pin the
    complete detached tree (including the extra relay Python) before shipping.
    """
    if bundle.is_symlink() or target.is_symlink() or not target.is_dir():
        raise ValueError("invalid recording build directories")
    bundle, target = bundle.resolve(strict=True), target.resolve(strict=True)
    if bundle.is_relative_to(target) or target.is_relative_to(bundle):
        raise ValueError("overlapping recording build directories")
    for name in ("runtimes", "recording-jail", "python"):
        if os.path.lexists(target / name):
            raise ValueError("refusing to replace recording assets")
    root = bundle / "runtimes/recording_upload"
    jail = bundle / "recording-jail"
    if (
        root.parent.is_symlink()
        or root.is_symlink()
        or not (root / "inventory.json").is_file()
        or os.path.lexists(jail) != restricted
        or os.path.lexists(root / "jail.json") != restricted
    ):
        raise ValueError("inconsistent recording build profile")
    if restricted:
        work = jail / "work"
        if jail.is_symlink() or work.lstat().st_mode != stat.S_IFDIR | 0o711 or any(work.iterdir()):
            raise ValueError("invalid recording work directory")
        # The sealed clients exec ../../python, not the model interpreter in
        # the jail. Preserve the instance descriptor used to compile entry.
        interpreter(target, proxy_source=bundle / "python")
        inventory(target / "python")  # Normalize modes without touching jail/work.
        jail.rename(target / "recording-jail")
    (target / "runtimes").mkdir()
    (target / "runtimes").chmod(0o755)
    root.rename(target / "runtimes/recording_upload")


def build(bundle: Path, *, cuda: bool, restricted: bool = False, npu: bool = False) -> None:
    check_profile(cuda, restricted, npu)
    root = bundle.resolve() / "runtimes/recording_upload"
    root.parent.mkdir(parents=True, exist_ok=True)
    assets = bundle.resolve() / "recording-jail" if restricted else root
    if restricted and (os.path.lexists(root) or os.path.lexists(assets)):
        raise ValueError("refusing to replace existing runtime")
    with tempfile.TemporaryDirectory(dir=root.parent) as temp:
        decoder = Path(temp) / "decoder"
        for tool, dest, flags in (
            ("build_decoder.py", decoder, []),
            ("build_models.py", assets, ["--cuda"] if cuda else []),
        ):
            subprocess.run(
                [sys.executable, "-B", HERE / tool, "--output", dest, *flags], check=True
            )
        for name in ("bin", "share"):
            shutil.copytree(decoder / name, assets / name, dirs_exist_ok=True)
    interpreter(assets)
    seal(bundle, root, cuda=cuda, restricted=restricted, npu=npu)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--cuda", action="store_true")
    parser.add_argument("--npu", action="store_true")
    parser.add_argument("--restricted", action="store_true")
    args = parser.parse_args()
    os.umask(0o022)
    build(args.bundle, cuda=args.cuda, restricted=args.restricted, npu=args.npu)
