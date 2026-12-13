"""Maintainer-only build of the non-setuid Bubblewrap helper and jailed account root."""

from __future__ import annotations

import hashlib
import os
import platform
import runpy
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

VERSION = "0.13.1"
NAME = f"bubblewrap-{VERSION}.tar.xz"
URL = f"https://github.com/containers/bubblewrap/releases/download/v{VERSION}/{NAME}"
SHA256 = "0e85c8702248b8dd64144f594147553650cdd0e4c951690345faace79c217c4d"
SITE = Path("python/lib/python3.12/site-packages")


def verify_source(path: Path) -> None:
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
            raise ValueError("wrong Bubblewrap source archive")


def _install(src: Path, target: Path, *, executable: bool = False) -> None:
    if not stat.S_ISREG(src.lstat().st_mode):
        raise ValueError("unexpected non-regular release input")
    with src.open("rb") as stream, target.open("xb") as output:
        shutil.copyfileobj(stream, output)
    target.chmod(0o555 if executable else 0o444)


def _notices(release: Path, src: Path, archive: Path) -> None:
    notices = release / "notices"
    notices.mkdir()
    _install(src / "COPYING", notices / "bubblewrap.COPYING")
    _install(archive, notices / NAME)
    # These are the exact packages used for the helper, seccomp policy and the
    # small glibc closure installed by isolation.rootfs. Keep source versions.
    packages = ("libcap2", "libseccomp2", "libc6", "libgcc-s1", "zlib1g")
    for package in packages:
        _install(Path("/usr/share/doc") / package / "copyright", notices / f"{package}.copyright")
    for license_name in ("GPL-2", "GPL-3", "LGPL-2.1", "LGPL-3"):
        _install(Path("/usr/share/common-licenses") / license_name, notices / license_name)
    versions = subprocess.check_output(
        [
            "dpkg-query",
            "-W",
            "-f=${binary:Package} ${Version} ${source:Package} ${source:Version}\\n",
            *packages,
        ],
        text=True,
    )
    (notices / "sources.txt").write_text(
        f"{SHA256}  {NAME}\n{URL}\n\nDebian bookworm package / source versions:\n{versions}"
        "https://snapshot.debian.org/package/\n"
    )


def build_bwrap(archive: Path, work: Path, release: Path) -> None:
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
            raise ValueError("wrong Bubblewrap source archive")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:xz") as tar:
            tar.extractall(work, filter="data")
    src = work / f"bubblewrap-{VERSION}"
    build = work / "bwrap-build"
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(work)}
    subprocess.run(
        [
            "meson",
            "setup",
            build,
            src,
            "--buildtype=release",
            "--wrap-mode=nodownload",
            "-Dtests=false",
            "-Dselinux=disabled",
            "-Dman=disabled",
            "-Dbash_completion=disabled",
            "-Dzsh_completion=disabled",
            "-Dbuild_rpath=$ORIGIN/python/lib",
        ],
        env=env,
        check=True,
    )
    subprocess.run(["meson", "compile", "-C", build, "bwrap"], env=env, check=True)
    # Both this executable and standalone CPython resolve ORIGIN-relative libraries;
    # the jailed process never gets the host's libcap or libseccomp search path.
    machine = platform.machine()
    if machine not in {"aarch64", "x86_64"}:
        raise ValueError("unsupported Bubblewrap architecture")
    debian_lib = Path(f"/usr/lib/{machine}-linux-gnu")
    for soname in ("libcap.so.2", "libseccomp.so.2"):
        _install((debian_lib / soname).resolve(strict=True), release / "python/lib" / soname)
    helper = release / "bwrap"
    _install(build / "bwrap", helper, executable=True)
    if (
        subprocess.check_output([helper, "--version"], text=True, env={}).strip()
        != f"bubblewrap {VERSION}"
    ):
        raise ValueError("unexpected Bubblewrap version")
    if (
        "security.capability" in os.listxattr(helper)
        or stat.S_IMODE(helper.stat().st_mode) != 0o555
    ):
        raise ValueError("unexpected privileged helper")
    _notices(release, src, archive)


def install_control(deploy: Path, release: Path) -> None:
    """The production input is the git archive, not a developer's working tree."""
    control = release / "control"
    portable = control / "portable"
    isolation = portable / "isolation"
    isolation.mkdir(parents=True)
    # Do not recursively copy other deployment strategies, private migration
    # utilities, acceptance drivers or per-module schedulers into the base.
    for name in (
        "provision_local.py",
        "provision_accounts.py",
        "provision_lane_socket.py",
        "managed_module_tick.py",  # provision_accounts shares the legacy Extensions schema
        "account_model_policy.py",
        "portable/control.py",
        "portable/devices.py",
        "portable/modules.py",
        "portable/model_policy.py",
        "portable/ports.py",
        "portable/link.py",
        "portable/runtime.py",
        "portable/bridge.py",
        "portable/jetstream.py",
        "portable/isolation/jail.py",
        "portable/isolation/policy.py",
        "portable/isolation/rootfs.py",
    ):
        source = deploy if name.startswith("portable/") else deploy / "account-runtime"
        _install(source / name, control / name)
    for package in (portable, isolation):
        (package / "__init__.py").touch(mode=0o444)


def install_worker(deploy: Path, release: Path) -> None:
    install_control(deploy, release)
    root = release / "rootfs"
    control = release / "control"
    build_rootfs = runpy.run_path(str(control / "portable/isolation/rootfs.py"))["build_rootfs"]
    build_rootfs(release / "python", root)
    _install(deploy / "portable/service.py", root / "service.py")
    _install(control / "account_model_policy.py", root / SITE / "account_model_policy.py")
    # Check the runtime in isolated mode, not through editable imports or the builder environment.
    subprocess.run(
        [
            release / "python/bin/python3.12",
            "-IBc",
            """
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / 'control'))
import provision_accounts, provision_local, portable.runtime, portable.bridge, portable.jetstream
from portable.isolation.policy import filter_fd
assert Path(provision_local.__file__).parent == Path.cwd() / 'control'
with filter_fd():
    assert str(Path.cwd() / 'python/lib/libseccomp.so.2') in Path('/proc/self/maps').read_text()
""",
        ],
        cwd=release,
        env={"PATH": ""},
        check=True,
    )
    subprocess.run(
        [
            root / "python/bin/python3.12",
            "-IBc",
            "import runpy; runpy.run_path('service.py', run_name='probe')",
        ],
        cwd=root,
        env={"PATH": ""},
        check=True,
    )
