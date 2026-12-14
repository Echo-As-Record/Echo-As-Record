"""Install only the fixed container launcher, worker endpoints and device root template."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def install_profile(here: Path, bundle: Path, spec: str) -> None:
    # These programs use -IBS: only the private interpreter's stdlib is on sys.path.
    lib = bundle / "python/lib/python3.12"
    shutil.copyfile(here / "ear_instance.py", lib / "ear_instance.py")
    (lib / "ear-instance.txt").write_text(spec + "\n", encoding="ascii")
    for name in ("ear_instance.py", "ear-instance.txt"):
        (lib / name).chmod(0o444)


def install_restricted(
    here: Path, bundle: Path, *, devices: bool, instance: str | None = None
) -> None:
    install_profile(here, bundle, instance or "default")
    source = here.parent / "compose-isolation"
    target = bundle / "lanes"
    target.mkdir()
    for name in ("backend.py", "ledger.py", "daemon.py"):
        shutil.copyfile(source / name, target / name)
    shutil.copyfile(here / "restricted.py", bundle / "restricted.py")
    root = bundle / "rootfs"
    shim = root / "lane-connect.so"
    subprocess.run(
        [
            "gcc",
            "-std=c11",
            "-O2",
            "-fPIC",
            "-shared",
            "-pthread",
            "-Wl,-z,relro,-z,now",
            "-o",
            shim,
            source / "lane-connect.c",
        ],
        check=True,
    )
    shim.chmod(0o555)
    for directory in (root, *root.rglob("*")):
        if directory.is_dir():
            directory.chmod(0o755)
    if not devices:
        return
    device = bundle / "device-template"
    device.mkdir()
    for lib in ("lib", "lib64", "usr", "python"):
        if (root / lib).is_dir():
            shutil.copytree(
                root / lib, device / lib, ignore=shutil.ignore_patterns("site-packages")
            )
    shutil.copytree(bundle / "device-packages", device / "python/lib/python3.12/site-packages")
    shutil.copyfile(here / "device_guard.py", device / "device_guard.py")
    shutil.copyfile(bundle / "python/lib/libseccomp.so.2", device / "python/lib/libseccomp.so.2")
    install_profile(here, device, instance or "default")
    (device / "etc").mkdir()
