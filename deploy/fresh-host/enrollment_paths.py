"""Read-only destination preflight; run from the independently reviewed root staging tree."""

import json
import os
import re
import stat
import sys
from pathlib import Path


def check_dirs(path, *, may_create=False):
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("noncanonical destination")
    for entry in (*reversed(path.parents), path):
        try:
            s = entry.lstat()
        except FileNotFoundError:
            if entry == path and may_create:
                return
            raise
        if not (stat.S_ISDIR(s.st_mode) and s.st_uid == s.st_gid == 0 and not s.st_mode & 0o022):
            raise ValueError("unsafe destination directory")


def check_file(path, mode, *, private_dir=False):
    check_dirs(path.parent, may_create=private_dir)
    try:
        s = path.lstat()
    except FileNotFoundError:
        return
    if not (
        stat.S_ISREG(s.st_mode)
        and stat.S_IMODE(s.st_mode) == mode
        and s.st_uid == s.st_gid == 0
        and s.st_nlink == 1
    ):
        raise ValueError("unsafe existing destination file")


def approved_limit(active, sealed):
    """Fresh packages request no headcount quota; replay cannot widen an existing approval."""
    prior = []
    for path in (active, sealed):
        try:
            raw = path.read_bytes()  # Only fixed root-owned receipt paths vetted by preflight.
        except FileNotFoundError:
            continue
        value = json.loads(raw)["limit"]
        if value != "unlimited" and not (type(value) is int and 1 <= value <= 16):
            raise ValueError("invalid prior network enrollment limit")
        prior.append(value)
    if len(set(prior)) > 1:
        raise ValueError("active and sealed network enrollment limits differ")
    return prior[0] if prior else "unlimited"


def preflight(name):
    if not re.fullmatch(r"ear-[a-f0-9]{12}", name):
        raise ValueError("unexpected unit name")
    root = Path("/etc/systemd/system")
    runtime = Path("/run/ear-fresh-network")
    check_file(Path("/usr/local/libexec/ear-fresh-network"), 0o755, private_dir=True)
    check_file(Path("/etc/sudoers.d/ear-fresh-network"), 0o440)
    for unit in ("ear-fresh-network.service", name + "-web.socket", name + "-web.service"):
        check_file(root / unit, 0o644)
    check_dirs(runtime, may_create=True)
    if os.path.lexists(runtime) and stat.S_IMODE(runtime.lstat().st_mode) != 0o700:
        raise ValueError("unexpected runtime directory mode")
    check_file(Path("/etc/ear-fresh-network.json"), 0o600)
    for leaf in ("active.json", "lock"):
        check_file(runtime / leaf, 0o600, private_dir=True)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(2)
    preflight(sys.argv[1])
    print(
        approved_limit(
            Path("/run/ear-fresh-network/active.json"), Path("/etc/ear-fresh-network.json")
        )
    )
