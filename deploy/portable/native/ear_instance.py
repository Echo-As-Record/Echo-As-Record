"""Immutable restricted release identity. No application settings, env or RPC input.

Installed beside the bundled standard library so -IBS supervisors can import it
without putting a site-packages directory or a working directory on sys.path.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Instance:
    name: str
    slot: int

    @classmethod
    def parse(cls, spec: str) -> Instance:
        if spec == "default":
            return cls("default", 0)
        match = re.fullmatch(r"([a-z][a-z0-9]{0,15}):([1-9][0-9]{0,2})", spec)
        if not match or match[1] in {"default", "portable", "recording"}:
            raise ValueError("expected restricted instance NAME:SLOT (slot 1..999)")
        return cls(match[1], int(match[2]))

    @property
    def base(self) -> Path:
        return Path("/var/lib") / (f"ear-{self.name}" if self.slot else "ear")

    @property
    def media(self) -> Path:
        return Path("/run") / (f"ear-{self.name}" if self.slot else "ear-recording")

    @property
    def user(self) -> int:
        return 10001 + 10 * self.slot

    @property
    def device_group(self) -> int:
        return self.user + 1

    @property
    def accounts(self) -> range:
        start = 200000 + 300000 * self.slot
        return range(start, start + 200000)

    @property
    def tasks(self) -> range:
        return range(self.accounts.stop, self.accounts.stop + 100000)

    def reserved(self, uid: int) -> bool:
        return uid in (self.user, self.device_group) or uid in self.accounts or uid in self.tasks

    def check_mapping(self, mapping: str) -> None:
        # Kernel uid_map/gid_map rows describe the mapped IDs *inside* the container.
        intervals = sorted(
            (int(a), int(a) + int(size))
            for a, _, size in (row.split() for row in mapping.splitlines())
        )
        for start, stop in (
            (self.user, self.device_group + 1),
            (self.accounts.start, self.tasks.stop),
        ):
            for low, high in intervals:
                if low <= start < high:
                    start = high
            if start < stop:
                raise RuntimeError("incomplete instance UID/GID mapping")

    def check_service(self, users, groups) -> None:
        # The OS reservation ties a slot to one name even while the instance is stopped.
        if any(e[2] in self.accounts or e[2] in self.tasks for e in (*users, *groups)):
            raise RuntimeError("reserved identities in use")
        if self.slot:
            name = f"ear-{self.name}"
            owners = [u for u in users if u.pw_uid == self.user or u.pw_name == name]
            if (
                len(owners) != 1
                or (owners[0].pw_name, owners[0].pw_uid, owners[0].pw_gid)
                != (name, self.user, self.user)
                or Path(owners[0].pw_shell).name not in {"false", "nologin"}
                or any(u.pw_uid == self.device_group for u in users)
                or any(u != owners[0] and self.reserved(u.pw_gid) for u in users)
            ):
                raise RuntimeError("dedicated instance user required")
            for gid in (self.user, self.device_group):
                matches = [g for g in groups if g.gr_gid == gid]
                if len(matches) != 1 or matches[0].gr_mem:
                    raise RuntimeError("dedicated instance groups required")

    def bind_state(self, base: Path) -> None:
        """Called under the exclusive state lock, before creating any application data."""
        marker = base / ".ear-instance"
        if not self.slot:
            if os.path.lexists(marker):
                raise RuntimeError("named state cannot be adopted by default instance")
            return
        expected = f"{self.name}:{self.slot}\n".encode("ascii")
        if not os.path.lexists(marker):
            if any(base.iterdir()):
                raise RuntimeError("refusing unmarked nonempty instance state")
            with marker.open("xb") as f:
                f.write(expected)
                f.flush()
                os.fsync(f.fileno())
        info = marker.lstat()
        if (
            info.st_uid != 0
            or info.st_mode != stat.S_IFREG | 0o600
            or info.st_nlink != 1
            or info.st_size != len(expected)
            or marker.read_bytes() != expected
        ):
            raise RuntimeError("restricted instance state mismatch")


def installed() -> Instance:
    path = Path(__file__).with_name("ear-instance.txt")
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_mode & 0o022
        or info.st_nlink != 1
        or info.st_uid != 0
        or info.st_size > 32
    ):
        raise RuntimeError("untrusted instance descriptor")
    return Instance.parse(path.read_text(encoding="ascii").removesuffix("\n"))
