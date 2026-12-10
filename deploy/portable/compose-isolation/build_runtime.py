"""Build a stock CPython root from immutable image files, never from tenant input."""

import os
import re
import shutil
import subprocess
import sysconfig
from pathlib import Path

ROOT = Path("/opt/ear-python-root")
PYTHON = Path("/usr/local/bin/python3.12")


def copy_file(source: Path) -> None:
    target = ROOT / source.relative_to("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        shutil.copyfile(source, target)
        target.chmod(0o555 if source.stat().st_mode & 0o111 else 0o444)


def main() -> None:
    ROOT.mkdir(mode=0o755)
    stdlib = Path(sysconfig.get_path("stdlib"))
    shutil.copytree(
        stdlib,
        ROOT / stdlib.relative_to("/"),
        ignore=shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc", "_tkinter.*.so"),
    )
    copy_file(PYTHON)
    for elf in (PYTHON, *sorted((stdlib / "lib-dynload").glob("*.so"))):
        if elf.name.startswith("_tkinter."):
            continue  # Slim omits libtk/libtcl; no GUI extension in this root.
        # Only pinned, trusted image binaries; no user-supplied input to ldd.
        report = subprocess.check_output(["ldd", str(elf)], text=True)
        if "not found" in report:
            raise RuntimeError("missing dynamic library")
        for _, path in re.findall(r"(=>\s+|^\s*)(/[^\s]+)\s+\(", report, re.MULTILINE):
            copy_file(Path(os.path.normpath(path)))
    # glibc cannot resolve $ORIGIN through /proc/self/exe in this deliberately proc-less root.
    shutil.copy2(ROOT / "usr/local/lib/libpython3.12.so.1.0", ROOT / "lib/x86_64-linux-gnu")
    (ROOT / "work").mkdir(mode=0o700)


if __name__ == "__main__":
    main()
