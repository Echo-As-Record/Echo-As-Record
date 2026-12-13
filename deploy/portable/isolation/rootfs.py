"""Build-time only: assemble a credential-free service root for start_worker.

The release builder supplies its verified, noneditable Python tree and an immutable
native glibc toolchain image. This is not a generic virtualenv or host Python copier.
"""

from __future__ import annotations

import os
import platform
import shutil
import stat
import sys
from pathlib import Path

# Fixed ABI closure for the pinned standalone CPython and locked EAR wheels. Other
# shared objects (including psycopg_binary.libs) belong to those verified wheels.
_SYSTEM = (
    "libc.so.6",
    "libdl.so.2",
    "libgcc_s.so.1",
    "libm.so.6",
    "libpthread.so.0",
    "libresolv.so.2",
    "librt.so.1",
    "libutil.so.1",
    "libz.so.1",
)
_LOADERS = {
    "x86_64": Path("/lib64/ld-linux-x86-64.so.2"),
    "aarch64": Path("/lib/ld-linux-aarch64.so.1"),
}
_STDLIB = Path("lib/python3.12")


def _layout() -> tuple[Path, tuple[Path, ...]]:
    machine = platform.machine()
    if (
        platform.system() != "Linux"
        or machine not in _LOADERS
        or sys.byteorder != "little"
        or sys.maxsize != 2**63 - 1
    ):
        raise ValueError("Python service root requires native Linux x86-64 or AArch64")
    loader = _LOADERS[machine]
    multiarch = f"{machine}-linux-gnu"
    return loader, (
        Path("/lib") / multiarch,
        Path("/usr/lib") / multiarch,
        Path("/usr/lib"),
        loader.parent,
    )


def _copy(src: Path, dest: Path, *, system: bool = False) -> None:
    info = src.lstat()
    owners = (0,) if system else (0, os.getuid())
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid not in owners
        or info.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
        or (not system and info.st_nlink != 1)
    ):
        raise ValueError("unsafe file in service runtime")
    dest.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with src.open("rb") as source, dest.open("xb") as target:
        shutil.copyfileobj(source, target)
    dest.chmod(0o555 if info.st_mode & 0o111 else 0o444)


def build_rootfs(python: Path, destination: Path) -> None:
    """Create a new /python root; publish only after completion and unpacked runtime tests.

    Input must already have been verified by the release builder. Never call on a
    live host installation, a user data directory, or an editable environment.
    """
    loader, directories = _layout()
    if (
        not python.is_absolute()
        or python.resolve(strict=True) != python
        or not destination.is_absolute()
        or destination.parent.resolve(strict=True) != destination.parent
        or destination.is_relative_to(python)
        or destination.name in {"", ".."}
    ):
        raise ValueError("separate canonical build directories required")
    packages = python / _STDLIB / "site-packages"
    executable = python / "bin/python3.12"
    for path in (executable, packages, packages / "ear_storage", packages / "ear_llm_gateway"):
        if path.resolve(strict=True) != path:
            raise ValueError("noncanonical Python release input")
    if not os.access(executable, os.X_OK) or any(packages.glob("*.pth")):
        raise ValueError("expected a standalone interpreter without site hooks")
    destination.mkdir(mode=0o700)
    for name in ("state", "grants", "tmp"):
        (destination / name).mkdir(mode=0o700)
    _copy(executable, destination / "python/bin/python3.12")
    # Don't walk release siblings (config, data, operator tools) or copy host modules.
    # Reject links and special files instead of dereferencing them into the release.
    for src in (python / _STDLIB).rglob("*"):
        name = src.relative_to(python)
        if src.is_symlink():
            raise ValueError("symlink in Python service tree")
        if src.is_dir():
            continue
        if "__pycache__" in name.parts or name.suffix == ".pyc":
            continue
        if name.parent == _STDLIB / "lib-dynload" and src.name.startswith(
            ("_tkinter.", "_dbm.", "_crypt.")
        ):
            continue  # not required by the locked service packages; no Tcl/Tk or libdb
        _copy(src, destination / "python" / name)
    # Resolve only named ABI files from the trusted build image. Avoid ldd on package
    # content, LD_LIBRARY_PATH, /etc/ld.so.cache, host bind mounts and host /proc.
    _copy(loader.resolve(strict=True), destination / loader.relative_to("/"), system=True)
    for lib in _SYSTEM:
        for directory in directories:
            source = directory / lib
            if source.is_file():
                _copy(
                    source.resolve(strict=True), destination / source.relative_to("/"), system=True
                )
                break
        else:
            raise ValueError(f"missing service ABI library: {lib}")
