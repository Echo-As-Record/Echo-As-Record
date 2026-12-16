"""One offline native processor slot. Stdlib only, including under -IBS.

The host release owns the file table, not the input stream. The companion
contains a table fingerprint and consecutive file bytes, no paths, links,
permissions, installer, grants or compressed data supplied to a root parser.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

POLICY = "native-processor.json"
_MAGIC = b"EAR-NATIVE-1\n"
_CHECK = """
import sys
from pathlib import Path
from ear_api.builtins import activate_native
activate_native(sys.argv[1], Path(sys.argv[2]))
"""


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _directory(path: Path, uid: int, mode: int = 0o755) -> None:
    info = path.lstat()
    if info.st_uid != uid or info.st_mode != stat.S_IFDIR | mode or (not uid and info.st_gid):
        raise ValueError("unsafe native processor directory")


def _header(raw: bytes) -> bytes:
    return _MAGIC + hashlib.sha256(raw).digest()


def _host(bundle: Path) -> dict[str, str]:
    # A separately reviewed replacement policy must target this same base.
    return {
        name: hashlib.sha256((bundle / name).read_bytes()).hexdigest()
        for name in (
            "ARCHITECTURE",
            "SOURCE_COMMIT",
            "module-grants.json",
            "restricted.py",
            "python/lib/python3.12/ear-instance.txt",
        )
        if (bundle / name).is_file()
    }


def pack(root: Path, bundle: Path, output, *, identifier: str, media: bool) -> None:
    """Maintainer only. Derive both artifacts from one final immutable build tree."""
    entries = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        name = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries[name] = [0o711 if name == "recording-jail/work" else 0o755]
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            entries[name] = [0o755 if info.st_mode & 0o111 else 0o644, info.st_size, digest]
        else:
            raise ValueError("unexpected native package entry")
    policy = {
        "host": _host(bundle),
        "version": 1,
        "id": identifier,
        "media": media,
        "entries": entries,
    }
    raw = json.dumps(policy, separators=(",", ":")).encode("ascii")
    with (bundle / POLICY).open("xb") as dest:
        dest.write(raw)
        os.fchmod(dest.fileno(), 0o444)
    output.write(_header(raw))
    for name, entry in entries.items():
        if len(entry) == 3:
            with (root / name).open("rb") as source:
                while block := source.read(1024 * 1024):
                    output.write(block)


class Slot:
    def __init__(self, bundle: Path, parent: Path):
        policy = bundle / POLICY
        uid = 0 if (bundle / "restricted.py").is_file() else os.geteuid()
        info = policy.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid not in (0, uid)
            or info.st_mode & 0o6022
            or info.st_nlink != 1
        ):
            raise ValueError("unsafe native release policy")
        raw = policy.read_bytes()
        data = json.loads(raw)
        if (
            data["host"] != _host(bundle)
            or data["version"] != 1
            or data["id"] != "recording_upload"
        ):
            raise ValueError("unsupported native processor policy")
        self.key = data["id"]
        self.media = data["media"]
        self.header = _header(raw)
        self.entries = data["entries"]
        for name in self.entries:
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or not path.parts or str(path) != name:
                raise ValueError("unsafe native release path")
        self.uid = uid
        self.root = parent / "processors"
        self.on = self.root / (self.key + ".enabled")
        self.off = self.root / (self.key + ".disabled")

    def current(self) -> Path | None:
        if not os.path.lexists(self.root):
            return None
        _directory(self.root, self.uid)
        paths = [p for p in self.root.iterdir() if not p.name.startswith(".stage-")]
        if not paths:
            return None
        if len(paths) != 1 or paths[0] not in (self.on, self.off):
            raise ValueError("conflicting native processor slots")
        path = paths[0]
        _directory(path, self.uid)
        return path

    def verify(self, root: Path) -> None:
        """Verify the complete tree before executing any broker, including as root."""
        _directory(root, self.uid)
        remaining = self.entries.copy()
        pending = [root]
        while pending:
            for path in pending.pop().iterdir():
                entry = remaining.pop(path.relative_to(root).as_posix(), None)
                if entry is None:
                    raise ValueError("extra processor entry")
                if len(entry) == 1:
                    _directory(path, self.uid, entry[0])
                    pending.append(path)
                    continue
                mode, size, digest = entry
                info = path.lstat()
                if (
                    info.st_uid != self.uid
                    or (not self.uid and info.st_gid)
                    or info.st_mode != stat.S_IFREG | mode
                    or info.st_nlink != 1
                    or info.st_size != size
                ):
                    raise ValueError("unsafe processor file")
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise ValueError("processor file changed")
        if remaining:
            raise ValueError("incomplete processor installation")

    def _unpack(self, source: Path, target: Path) -> None:
        if not source.is_absolute() or source.resolve(strict=True) != source:
            raise ValueError("expected absolute native archive path")
        before = source.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_uid not in (0, self.uid):
            raise ValueError("unsafe archive source")
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not os.path.samestat(before, info)
                or info.st_uid not in (0, self.uid)
                or info.st_mode & 0o6022
                or info.st_nlink != 1
                or stream.read(len(self.header)) != self.header
            ):
                raise ValueError("unapproved native archive")
            directories = [target]
            for name, entry in self.entries.items():
                path = target / name
                if len(entry) == 1:
                    path.mkdir(mode=0o700)
                    path.chmod(entry[0])
                    directories.append(path)
                    continue
                mode, remaining, expected = entry
                digest = hashlib.sha256()
                with path.open("xb") as out:
                    while remaining:
                        chunk = stream.read(min(remaining, 1024 * 1024))
                        if not chunk:
                            raise ValueError("truncated native archive")
                        digest.update(chunk)
                        out.write(chunk)
                        remaining -= len(chunk)
                    if digest.hexdigest() != expected:
                        raise ValueError("native digest mismatch")
                    out.flush()
                    os.fchmod(out.fileno(), mode)
                    os.fsync(out.fileno())
            if stream.read(1):
                raise ValueError("trailing native archive data")
        target.chmod(0o755)
        for directory in reversed(directories):
            _sync(directory)

    def _check(self, root: Path, drop) -> None:
        if os.geteuid() == 0 and drop is None:
            raise ValueError("unprivileged preflight required")
        subprocess.run(
            [sys.executable, "-IBc", _CHECK, self.key, root],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"LANG": "C.UTF-8"},
            preexec_fn=drop,
            check=True,
            timeout=60,
        )

    def manage(self, args: list[str], *, drop=None) -> str:
        """Caller owns the same exclusive instance lock as startup."""
        if len(args) != 2 or self.uid != os.geteuid():
            raise ValueError("invalid processor command")
        action, target = args
        slot = self.current()
        if action == "install":
            if slot is not None:
                raise ValueError("processor already installed")
            if not self.root.exists():
                self.root.mkdir(mode=0o700)
                self.root.chmod(0o755)
                _sync(self.root.parent)
            _directory(self.root, self.uid)
            with tempfile.TemporaryDirectory(dir=self.root, prefix=".stage-") as staging:
                stage = Path(staging)
                tree = stage / "payload"
                tree.mkdir(mode=0o700)
                self._unpack(Path(target), tree)
                stage.chmod(0o711)
                self._check(tree, drop)
                tree.rename(self.off)
        elif target != self.key:
            raise ValueError("unexpected processor identity")
        elif action == "info":
            return json.dumps(
                {"id": self.key, "installed": slot is not None, "enabled": slot == self.on}
            )
        elif slot is None:
            raise ValueError("processor not installed")
        elif action == "enable":
            self.verify(slot)
            self._check(slot, drop)
            if slot == self.off:
                slot.rename(self.on)
        elif action == "disable":
            if slot == self.on:
                slot.rename(self.off)
        elif action == "uninstall" and slot == self.off:
            self.verify(slot)
            with tempfile.TemporaryDirectory(dir=self.root, prefix=".stage-") as staging:
                slot.rename(Path(staging) / "removed")
                _sync(self.root)
        else:
            raise ValueError("disable the processor before uninstalling")
        _sync(self.root)
        return f"{action}: {self.key}"


def activate(bundle: Path, parent: Path) -> None:
    """Application only. Restricted parent has already checked the root-only jail."""
    from ear_api.builtins import activate_native

    slot = Slot(bundle, parent)
    if slot.current() == slot.on:
        if not (bundle / "restricted.py").is_file():
            slot.verify(slot.on)
        activate_native(slot.key, slot.on)
