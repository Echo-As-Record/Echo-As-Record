"""One-way device-free → managed marker transition, with no authority to admit a purge."""

import os
import secrets
from contextlib import ExitStack, suppress
from pathlib import Path

from ear_api import device_never as d
from ear_api.account_directory import AccountDirectory


def _replace(fd: int, name: str, data: bytes) -> None:
    # Never truncate a marker; older code also compares these three exact files.
    temp = ".ear-genesis-" + secrets.token_hex(16)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(temp, flags, 0o400, dir_fd=fd), "wb") as stream:
        try:
            os.fchmod(stream.fileno(), 0o400)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=fd)


def transition(config: Path, directory: Path, old_generation: str, new_generation: str) -> None:
    # Both generations come from one previously persisted, verified host intent.
    # The host has stopped the API and all helpers before allowing these RW binds.
    d._need(old_generation != new_generation and not config.samefile(directory))
    old = d._marker(directory, d.PROFILE, old_generation)
    new = d._marker(directory, d.MANAGED, new_generation)
    store = AccountDirectory(directory / "accounts.json")
    with store.lifecycle_migration_guard(), ExitStack() as stack:

        def open_dir(p: Path) -> int:
            fd = os.open(p, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            stack.callback(os.close, fd)
            return fd

        cfd, dfd = open_dir(config), open_dir(directory)
        sealed = d._read(config, d.GENESIS)
        twin = d._read(directory, d.TWIN)
        if sealed == old or twin == old:
            d._need(not os.path.lexists(config / d.CLIENT))
        try:
            active = d._read(config, d.ACTIVE)
        except FileNotFoundError:
            active = None
        # Ordered and crash resumable. Missing original admission alone is NOT
        # evidence of a prior migration. A mixed state cannot authorize a ticket.
        d._need(
            (sealed, twin, active)
            in (
                (old, old, old),
                (old, new, old),
                (old, new, None),
                (new, new, None),
            )
        )
        if twin == old:
            _replace(dfd, d.TWIN, new)
        os.fsync(dfd)
        if active is not None:
            os.unlink(d.ACTIVE, dir_fd=cfd)
        os.fsync(cfd)
        if sealed == old:
            _replace(cfd, d.GENESIS, new)
        os.fsync(cfd)
        d._need(d._read(config, d.GENESIS) == d._read(directory, d.TWIN) == new)
        d._need(not os.path.lexists(config / d.ACTIVE))
