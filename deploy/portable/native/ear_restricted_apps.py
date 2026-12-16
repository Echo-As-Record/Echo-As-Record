"""Offline commands under the restricted launcher's instance lock (stdlib only).

Only release-pinned bytes cross into the root-owned registry. ZIP parsing, module
checks and imports belong exclusively to a fresh, unprivileged app interpreter.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

_LIMIT = 8 * 1024 * 1024
_VERIFY = """
import sys
from pathlib import Path
from ear_api.official_apps import restricted_preflight
restricted_preflight(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4])
"""


def _read(path: Path, limit: int) -> bytes:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("expected canonical absolute file")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o6022 or info.st_nlink != 1:
        raise ValueError("expected root-owned regular file")
    fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY)
    with os.fdopen(fd, "rb") as stream:
        opened = os.fstat(fd)
        if not os.path.samestat(info, opened) or not 0 < opened.st_size <= limit:
            raise ValueError("invalid input size or identity")
        data = stream.read(limit + 1)
        if len(data) != opened.st_size:
            raise ValueError("changed input")
        return data


def manage(bundle: Path, root: Path, user: int, args: list[str], drop: Callable[[], None]) -> None:
    if not args or args[0] not in {"list", "info", "install", "enable", "disable", "uninstall"}:
        raise ValueError("unknown command")
    action = args[0]
    if len(args) != (1 if action == "list" else 2):
        raise ValueError("wrong argument count")
    pins = json.loads(_read(bundle / "official-apps.json", 16384))
    blob = b""
    key = "" if action == "list" else args[1]
    if action == "install":
        blob = _read(Path(key), _LIMIT)
        digest = hashlib.sha256(blob).hexdigest()
        matches = [name for name, pin in pins.items() if pin == digest]
        if len(matches) != 1:
            raise ValueError("unapproved application")
        key = matches[0]
    if action != "list" and (not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key) or key not in pins):
        raise ValueError("unknown application")
    if not os.path.lexists(root):
        root.mkdir(mode=0o700)
        os.chown(root, 0, user)
        root.chmod(0o750)
        with_parent = os.open(root.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(with_parent)
        finally:
            os.close(with_parent)
    info = root.lstat()
    if (info.st_uid, info.st_gid, info.st_mode) != (0, user, stat.S_IFDIR | 0o750):
        raise ValueError("unsafe registry")
    # The verifier only supplies a success/failure status. Never interpret output
    # from the service identity as a path, digest, privilege or registry change.
    subprocess.run(
        [sys.executable, "-IBc", _VERIFY, root, bundle, action, key],
        input=blob,
        stdout=None if action in {"list", "info"} else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={"LANG": "C.UTF-8"},
        cwd="/",
        preexec_fn=drop,
        timeout=60,
        check=True,
    )
    if action in {"list", "info"}:
        return
    off = root / f"{key}.disabled"
    on = root / f"{key}.enabled"
    # No unprivileged output is used for slot selection. The nonce is part of
    # the atomic enable rename, not a second state file or writable counter.
    if key == "activity_notes":
        slots = [
            p
            for p in root.iterdir()
            if re.fullmatch(r"activity_notes\.(disabled|enabled\.[a-f0-9]{32})", p.name)
        ]
        on = root / f"{key}.enabled.{secrets.token_hex(16)}"
    else:
        slots = [path for path in (off, on) if os.path.lexists(path)]
    if action == "install":
        if slots:
            raise ValueError("duplicate application")
        with tempfile.TemporaryDirectory(dir=root, prefix=".stage-") as stage:
            path = Path(stage) / "package"
            with path.open("xb") as stream:
                stream.write(blob)
                stream.flush()
                os.fchown(stream.fileno(), 0, user)
                os.fchmod(stream.fileno(), 0o440)
                os.fsync(stream.fileno())
            path.replace(off)
    else:
        (slot,) = slots
        if action == "uninstall":
            slot.unlink()
        elif (slot == off) == (action == "enable"):
            slot.replace(on if action == "enable" else off)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    print(f"{action}: {key}")
