"""Release-time build of a relocatable PostgreSQL, never an end-user installer."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

VERSION = "17.12"
SHA256 = "9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55"
SOURCE = f"postgresql-{VERSION}"


def build_postgres(archive: Path, work: Path, release: Path) -> None:
    if (release / "postgresql").exists():
        raise FileExistsError("refusing to replace bundled database")
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != SHA256:
            raise ValueError("wrong PostgreSQL source archive")
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:bz2") as tar:
            tar.extractall(work, filter="data")
    src = work / SOURCE
    # PostgreSQL resolves share and library paths relative to the executable. Stage
    # with DESTDIR; never connect to a database or install into the build host.
    stage = work / "pg-stage"
    stage.mkdir()
    prefix = "/ear-release/postgresql"
    env = {"PATH": os.environ["PATH"], "LC_ALL": "C", "TZ": "UTC"}
    subprocess.run(
        [
            "./configure",
            f"--prefix={prefix}",
            "--without-readline",
            "--without-zlib",
            "--without-icu",
            "--without-llvm",
            "--disable-rpath",
        ],
        cwd=src,
        env=env,
        check=True,
    )
    make = ["make", "-s", f"-j{min(4, os.cpu_count() or 1)}"]
    subprocess.run(make, cwd=src, env=env, check=True)
    subprocess.run([*make, "install", f"DESTDIR={stage}"], cwd=src, env=env, check=True)
    installed = stage / prefix.lstrip("/")
    dest = release / "postgresql"
    dest.mkdir()
    (dest / "bin").mkdir()
    for name in ("initdb", "postgres", "pg_controldata"):
        shutil.copy2(installed / "bin" / name, dest / "bin" / name)
    for name in ("share", "lib"):
        shutil.copytree(installed / name, dest / name, symlinks=True)
    shutil.copy2(src / "COPYRIGHT", dest / "COPYRIGHT")
    # Only the database children need this private library path. No host PG config.
    child_env = {"PATH": "", "LC_ALL": "C", "LD_LIBRARY_PATH": str(dest / "lib")}
    check = subprocess.check_output([dest / "bin/postgres", "--version"], env=child_env, text=True)
    if check.strip() != f"postgres (PostgreSQL) {VERSION}":
        raise ValueError("bundled PostgreSQL version mismatch")
    (dest / "SOURCE.sha256").write_text(f"{SHA256}  {SOURCE}.tar.bz2\n")
    # No cluster state or credentials belong in the release.
