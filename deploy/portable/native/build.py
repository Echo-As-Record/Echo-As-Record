"""Maintainer-side Linux/glibc x86-64 release builder. Never called on application startup."""

from __future__ import annotations

import argparse
import hashlib
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
PBS = "72748da13197c1fb161e3afeef20a6a385ff24f2165e6e2758e47008e7faba4c"
PYTHON = "python/bin/python3.12"
LIB = Path("lib/python3.12/site-packages")


def unpack_python(archive, destination):
    with archive.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != PBS:
            raise ValueError("wrong standalone Python artifact (see native README)")
        f.seek(0)
        with tarfile.open(fileobj=f, mode="r:gz") as tar:
            for item in tar:
                # No host Python, installer, developer headers or scripts with build-time shebangs.
                name = Path(item.name)
                if not (
                    name.as_posix() == PYTHON
                    or name.is_relative_to("python/share/licenses")
                    or name.is_relative_to("python/lib")
                ):
                    continue
                if (
                    name.is_relative_to(Path("python") / LIB)
                    or "ensurepip" in name.parts
                    or "__pycache__" in name.parts
                ):
                    continue
                tar.extract(item, destination, filter="data")


def build(python_archive, work):
    release = work / "ear-portable"
    release.mkdir()
    unpack_python(python_archive, release)
    python = release / PYTHON
    venv = work / "wheels-env"
    subprocess.run(
        [
            "uv",
            "sync",
            "--locked",
            "--package",
            "ear-api",
            "--no-editable",
            "--no-dev",
            "--link-mode",
            "copy",
            "--python",
            str(python),
        ],
        cwd=REPO,
        env={
            **os.environ,
            "UV_PROJECT_ENVIRONMENT": str(venv),
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_COMPILE_BYTECODE": "0",
        },
        check=True,
    )
    deps = venv / LIB
    if list(deps.glob("*.pth")) not in ([], [deps / "_virtualenv.pth"]):
        raise ValueError("unexpected startup hook or editable dependency in runtime")
    for link in deps.rglob("*"):
        if link.is_symlink() and not link.resolve(strict=True).is_relative_to(deps):
            raise ValueError("dependency escapes runtime")
    shutil.copytree(
        deps,
        release / "python" / LIB,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.pyc",
            "_virtualenv.pth",
            "_virtualenv.py",
            "direct_url.json",
            "uv_cache.json",
            "uv_build.json",
        ),
    )
    for name in ("ear", "supervisor.py", "README.md"):
        shutil.copyfile(HERE / name, release / name)
    (release / "ear").chmod(0o755)
    # No editable checkout, external interpreter, pip or executable search path in probe.
    subprocess.run(
        [
            python,
            "-IBc",
            "import sys,ssl,sqlite3,psycopg,ear_api,httpx,uvicorn;"
            "from pathlib import Path;from importlib.util import find_spec;"
            "from ear_api.portable_bootstrap import main;"
            "from ear_api.module_manifests import discover_internal_modules,"
            "discover_installed_modules;"
            "p=Path(ear_api.__file__).parent;assert p.is_relative_to(Path(sys.prefix));"
            "assert (p/'static/results-settings.js').is_file();"
            "assert discover_internal_modules() and discover_installed_modules();"
            "assert find_spec('pip') is None",
        ],
        cwd=work,
        env={"PATH": "", "HOME": str(work)},
        check=True,
    )
    return release


def publish(python_archive, output, scratch):
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("this release target requires a Linux x86_64 build host")
    if output.exists():
        raise FileExistsError("refusing to replace release")
    # Pack beside the destination, then no-replace link: a failed build is never published.
    with (
        tempfile.TemporaryDirectory(prefix="ear-build-", dir=scratch) as temp,
        tempfile.NamedTemporaryFile(prefix=".ear-", dir=output.parent) as artifact,
    ):
        release = build(python_archive, Path(temp).resolve())
        with tarfile.open(fileobj=artifact, mode="w:gz", compresslevel=5) as tar:
            tar.add(release, arcname="ear-portable")
        artifact.flush()
        os.fsync(artifact.fileno())
        os.link(artifact.name, output)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--python-archive", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--scratch", type=Path, help="large temporary filesystem, not the release")
    args = p.parse_args()
    publish(args.python_archive, args.output, args.scratch)


if __name__ == "__main__":
    main()
