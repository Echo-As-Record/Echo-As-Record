"""Linux topology checks for host-provisioned account directories."""

from __future__ import annotations

import errno
import os
import re
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ear_api.directory_primitives import GatewayError

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _overlap(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


@contextmanager
def _directory(
    path: Path, *, trusted_parents: bool = False, metadata_only: bool = False
) -> Iterator[int]:
    if path.anchor != "/" or ".." in path.parts:
        raise ValueError("absolute canonical directory required")
    flags = _FLAGS | (os.O_PATH if metadata_only else 0)
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            if trusted_parents:
                parent = os.fstat(fd)
                if parent.st_uid not in (0, os.geteuid()) or (
                    parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX
                ):
                    raise ValueError("untrusted private directory parent")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _private(info: os.stat_result) -> bool:
    return info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700


def _mount_id(fd: int) -> int:
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("mount identity unavailable")


def _mount_path(word: str) -> Path:
    return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), word))


@dataclass(frozen=True)
class _Mount:
    device: str
    root: Path
    point: Path


def _mounts() -> dict[int, _Mount]:
    # st_dev alone cannot detect bind mounts, including aliases of a subtree.
    # Linux mountinfo provides both the visible mountpoint and the filesystem root.
    mounts = {}
    for line in Path("/proc/self/mountinfo").read_text(errors="surrogateescape").splitlines():
        mount, _, device, root, point, *_ = line.split(" ")
        mounts[int(mount)] = _Mount(device, _mount_path(root), _mount_path(point))
    return mounts


def _mount_for(mounts: Mapping[int, _Mount], identity: int) -> _Mount:
    if identity not in mounts:
        raise ValueError("mount changed")
    return mounts[identity]


@dataclass(frozen=True)
class _Root:
    path: Path
    identity: tuple[int, int, int]


def _coordinates(
    path: Path, mounts: Mapping[int, _Mount], *, private: bool = False, may_be_missing: bool = False
) -> tuple[_Root, tuple[str, Path]]:
    ancestor = path
    while True:
        try:
            # Inspect metadata without requiring directory listing rights. The
            # mounted broker directory may permit lookup of named files only.
            with _directory(ancestor, trusted_parents=private, metadata_only=True) as fd:
                info = os.fstat(fd)
                if private and not _private(info):
                    raise ValueError("root must be owner-private")
                identity = _mount_id(fd)
                mount = _mount_for(mounts, identity)
                return (
                    _Root(path, (info.st_dev, info.st_ino, identity)),
                    (mount.device, mount.root / path.relative_to(mount.point)),
                )
        except FileNotFoundError:
            if not may_be_missing or ancestor == ancestor.parent:
                raise
            ancestor = ancestor.parent


_Coordinate = tuple[Path, tuple[str, Path]]


def _footprint(path: Path, mounts: Mapping[int, _Mount]) -> list[_Coordinate]:
    return [
        (path, _coordinates(path, mounts, may_be_missing=True)[1]),
        *(
            (m.point, (m.device, m.root))
            for m in mounts.values()
            if m.point != path and m.point.is_relative_to(path)
        ),
    ]


def _same_file(path: Path, other: Path) -> bool:
    try:
        return path.samefile(other)
    except FileNotFoundError:
        return False


def _require_disjoint(
    coordinates: Sequence[_Coordinate], against: Sequence[_Coordinate], *, message: str
) -> None:
    for index, (path, (device, physical_path)) in enumerate(coordinates):
        for other, (other_device, other_path) in (*coordinates[:index], *against):
            if (
                _overlap(path, other)
                or (device == other_device and _overlap(physical_path, other_path))
                or _same_file(path, other)
            ):
                raise ValueError(message)


def _require_no_nested_mounts(path: Path, mounts: Mapping[int, _Mount]) -> None:
    if any(m.point != path and m.point.is_relative_to(path) for m in mounts.values()):
        raise ValueError("private paths must not contain nested mountpoints")


def require_disjoint_spools(spools: Sequence[Path], static: Path | None) -> None:
    """Validate account queue assignments, including separate bind-mount aliases."""
    if not spools:
        return
    mounts = _mounts()
    writable = []
    for spool in spools:
        path = spool.resolve()
        _require_no_nested_mounts(path, mounts)
        writable.append((path, _coordinates(path, mounts, may_be_missing=True)[1]))
    _require_disjoint(
        writable,
        _footprint(static.resolve(strict=True), mounts) if static is not None else (),
        message="recording spools must be disjoint",
    )


def require_private_settings_root(path: Path) -> None:
    """Require a stable, owner-private local directory, with no file bind mounts inside."""
    if not path.name or path.resolve(strict=True) != path:
        raise ValueError("canonical private settings directory required")
    mounts = _mounts()
    _coordinates(path, mounts, private=True)
    _require_no_nested_mounts(path, mounts)


def require_disjoint_settings(
    spools: Sequence[Path],
    static: Path | None,
    directories: Sequence[Path],
    files: Sequence[Path],
) -> None:
    """Keep broker and mutable settings out of queues, static files and each other."""
    if not (directories or files):
        return
    mounts = _mounts()
    reserved = [item for path in spools for item in _footprint(path.resolve(), mounts)]
    if static is not None:
        reserved.extend(_footprint(static.resolve(strict=True), mounts))
    for path in (*directories, *files):
        if not path.is_absolute() or not path.name or path.resolve() != path:
            raise ValueError("canonical private settings paths required")
    for directory in directories:
        footprint = _footprint(directory, mounts)
        for item in footprint:
            _require_disjoint([item], reserved, message="private settings paths must be disjoint")
        reserved.extend(footprint)
    for path in files:
        try:
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            _, (device, parent) = _coordinates(path.parent, mounts, may_be_missing=True)
            physical = device, parent / path.name
        else:
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("private settings must be single-link files")
                mount = _mount_for(mounts, _mount_id(fd))
                physical = mount.device, mount.root / path.relative_to(mount.point)
            finally:
                os.close(fd)
        item = (path, physical)
        _require_disjoint([item], reserved, message="private settings paths must be disjoint")
        reserved.append(item)


class InteractionPaths:
    """Allow separately mounted account roots, but never cross mounts within them."""

    def __init__(self, catalog: Path, roots: Mapping[str, Path], spools: Sequence[Path]) -> None:
        self._roots = {}
        mounts = _mounts()
        coordinates = []
        for path in (catalog, *roots.values()):
            if not path.name or path.resolve(strict=True) != path:
                raise ValueError("interaction paths must be canonical directories")
        for subject, path in roots.items():
            root, physical = _coordinates(path, mounts, private=True)
            self._roots[subject] = root
            coordinates.append((path, physical))
        _, physical = _coordinates(catalog, mounts)
        coordinates.append((catalog, physical))
        spool_coordinates = [item for spool in spools for item in _footprint(spool, mounts)]
        _require_disjoint(
            coordinates,
            spool_coordinates,
            message="interaction paths must be disjoint from roots, catalog and spools",
        )
        for path, _ in coordinates:
            _require_no_nested_mounts(path, mounts)

    def module(self, subject: str, module_id: str) -> Path | None:
        root = self._roots.get(subject)
        if root is None:
            return None
        path = root.path / module_id  # module_id comes only from the validated catalog.
        try:
            with _directory(root.path, trusted_parents=True) as fd:
                info = os.fstat(fd)
                identity = _mount_id(fd)
                if not _private(info) or (info.st_dev, info.st_ino, identity) != root.identity:
                    raise ValueError("interaction root changed")
                try:
                    child = os.open(module_id, _FLAGS, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES}:
                        return None
                    raise
                try:
                    if not _private(os.fstat(child)) or _mount_id(child) != identity:
                        return None
                    if any(mount.point.is_relative_to(path) for mount in _mounts().values()):
                        return None
                    return path
                finally:
                    os.close(child)
        except (OSError, ValueError):
            raise GatewayError(503, "store_unavailable") from None
