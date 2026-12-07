"""Linux test launcher: bind ONLY installed code inside a private user/mount ns.

No sudo, host mount, custom service account or privilege grants. Drops all
supplemental groups, capabilities and host uid before executing package code.
The mapped primary gid lets the ordinary scheduler connect to mode 0660 socket.
"""

import os
import subprocess
import sys
from pathlib import Path


def main():
    arena, inner, host, worker = sys.argv[1:]
    arena, worker = Path(arena), Path(worker)
    mapping = [
        list(map(int, line.split())) for line in Path("/proc/self/uid_map").read_text().splitlines()
    ]
    assert os.getuid() == 0 and int(host) > 0 and [0, int(host), 1] in mapping
    assert arena.is_absolute() and int(inner) > 0 and worker.name == "worker.py"

    # Target directories/files were prepared by the ordinary test uid. Mounts
    # are visible only to this unshared namespace; remount code read-only.
    def bind(source, name):
        target = arena / name
        subprocess.run(["mount", "--bind", str(source), str(target)], check=True)
        subprocess.run(["mount", "-o", "remount,bind,ro", str(target)], check=True)

    bind(sys.base_prefix, "python")
    bind(arena / "deps", "deps")  # Only the staged runtime wheels, never the host venv.
    # First-party sources were installed read-only (not chmod'd in the checkout).
    os.chdir(arena)
    python = arena / "python/bin" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    env = {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "PYTHONPATH": str(arena / "lib") + ":" + str(arena / "deps"),
        "PYTHONNOUSERSITE": "1",
    }
    os.execvpe(
        "setpriv",
        [
            "setpriv",
            "--reuid",
            inner,
            "--regid",
            "0",
            "--clear-groups",
            "--no-new-privs",
            str(python),
            "-B",
            "-S",
            str(arena / "worker.py"),
        ],
        env,
    )


if __name__ == "__main__":
    main()
