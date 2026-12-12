"""Portable non-purge device routes. Caller holds the account admission lease.

Only a trusted first activation or an admitted device can allocate an inbox.
A consumer must never invoke the create-or-migrate Inbox or Registry constructors.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from ear_materials import Inbox, MaterialRejected
from ear_materials.inbox import _SCHEMA, _schema_signature, _secure_file
from ear_materials.originals import OriginalRequest

from ear_device_exchange.managed_layout import _TAG, identity, need
from ear_device_exchange.registry import ExchangeError, Registry, private_directory


@cache
def _schema(sql: str) -> tuple[tuple, ...]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(sql)
        return _schema_signature(db)


def _database(path: Path) -> tuple[int, int]:
    # Do not open an extra descriptor on a DB (SQLite POSIX locks).
    info = path.lstat()
    _secure_file(info)
    for suffix in ("-shm", "-wal", "-journal"):
        with suppress(FileNotFoundError):
            _secure_file(Path(str(path) + suffix).lstat())
    return info.st_dev, info.st_ino


def _route(parent: Path, subject: str) -> Path:
    need(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject))
    return parent / hashlib.sha256(subject.encode("ascii")).hexdigest()


def _pins(path: Path) -> tuple:
    private_directory(path.parent)
    private_directory(path)
    return identity(path.parent), identity(path), _database(path / "materials.sqlite3")


def _portable(root: Path) -> tuple:
    # Use the host's path/mount policy, never import the networked worker or SDK.
    from ear_api.directory_primitives import decode_json_object
    from ear_api.interaction_paths import require_private_settings_root
    from ear_api.private_settings import PrivateSettingsFile

    require_private_settings_root(root)
    state, materials = root / "state", root / "materials"
    for folder in (state, materials):
        private_directory(folder)
        need(_TAG not in os.listxattr(folder, follow_symlinks=False))
    need(not os.path.lexists(state / "purge-layout.json"))
    config = PrivateSettingsFile(root / "control/exchange.json", 4096, "device_module_unavailable")
    with config.locked(write=False) as fd:
        row = decode_json_object(config.read(fd) or b"{}", max_bytes=4096)
        need(
            row.keys() == {"state_dir", "materials_root", "audio_target", "bind"}
            and row["state_dir"] == "/state/data/devices/state"
            and row["materials_root"] == "/state/data/devices/materials"
            and row["audio_target"] == "speech"
            and type(row["bind"]) is str
        )
        config_pin = identity(config.path)
    return (
        identity(root),
        identity(state),
        identity(materials),
        identity(config.path.parent),
        config_pin,
    )


def _sources(path: Path, subject: str, expected: tuple[int, int] | None) -> set[str]:
    if expected is None:
        need(not os.path.lexists(path))
        return set()
    need(_database(path) == expected)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        need(_schema_signature(db) == _schema(Registry.SCHEMA + Registry.ADMIN_SCHEMA))
        # Revocation ends upload authority, not ownership of earlier receipts.
        rows = db.execute("SELECT device_id FROM exchange_devices_v1 WHERE account=?", (subject,))
        result = set()
        for (device_id,) in rows:
            need(isinstance(device_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id))
            result.add("phone:" + device_id)
        need(_database(path) == expected)
        return result


class _Existing(Inbox):
    """An existing ordinary route, not a bound/purge database. No CREATE paths."""

    def __init__(self, path: Path) -> None:
        self.root, self._binding = path, None
        self._pins = _pins(path)

    def _check_root(self) -> None:
        super()._check_root()
        need(_pins(self.root) == self._pins)

    @contextmanager
    def _connect(
        self, *, initialize: bool = False, readonly: bool = False
    ) -> Iterator[sqlite3.Connection]:
        need(not initialize)
        self._check_root()
        mode = "ro" if readonly else "rw"
        try:
            with closing(sqlite3.connect(self._path.as_uri() + "?mode=" + mode, uri=True)) as db:
                self._check_root()
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA query_only=ON" if readonly else "PRAGMA synchronous=FULL")
                need(_schema_signature(db) == _schema(_SCHEMA))
                clock = db.execute(
                    "SELECT singleton,observed FROM material_tick_clock_v1"
                ).fetchall()
                need(
                    len(clock) == 1
                    and clock[0][0] == 1
                    and type(clock[0][1]) is int
                    and clock[0][1] >= 0
                )
                yield db
        except sqlite3.Error:
            raise ExchangeError("unavailable") from None


class _AccountInbox(_Existing):
    # _connect validates every source against this subject in the same transaction.
    _sources_verified = True

    def __init__(self, root: Path, subject: str, pins: tuple) -> None:
        self._host, self._subject, self._host_pins = root, subject, pins
        self._registry = root / "state/devices.sqlite3"
        self._registry_pin = _database(self._registry) if os.path.lexists(self._registry) else None
        super().__init__(_route(root / "materials", subject))
        for path in (self._registry, self._path):
            if os.path.lexists(path):
                need(_TAG not in os.listxattr(path, follow_symlinks=False))

    @contextmanager
    def _connect(
        self, *, initialize: bool = False, readonly: bool = False
    ) -> Iterator[sqlite3.Connection]:
        need(_portable(self._host) == self._host_pins)
        with super()._connect(initialize=initialize, readonly=readonly) as db:
            # Freeze source validation and the later selection in one snapshot.
            db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
            sources = _sources(self._registry, self._subject, self._registry_pin)
            need(
                all(
                    row[0] in sources
                    for row in db.execute("SELECT DISTINCT source FROM materials_v1")
                )
            )
            self._check_root()
            need(_portable(self._host) == self._host_pins)
            yield db


@contextmanager
def _allocate(parent: Path, subject: str) -> Iterator[Path]:
    """Serialize only first allocation with activation, never the upload itself."""
    private_directory(parent)
    path = _route(parent, subject)
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        need(os.path.samestat(os.fstat(fd), parent.lstat()))
        if not os.path.lexists(path):
            os.mkdir(path.name, mode=0o700, dir_fd=fd)
            Inbox(path)  # This directory was created exclusively in this critical section.
            os.fsync(fd)
        yield path
    finally:
        os.close(fd)


def device_inbox(parent: Path, subject: str) -> Inbox:
    """Admitted device writer. Never repair or reseed an existing route."""
    with _allocate(parent, subject) as path:
        return _Existing(path)


def account_inbox(root: Path, subject: str) -> Inbox | None:
    """Read-only route discovery. The admission lease must cover use of the result."""
    pins = _portable(root)
    path = _route(root / "materials", subject)
    if not os.path.lexists(path):
        return None
    inbox = _AccountInbox(root, subject, pins)
    with inbox._connect(readonly=True):
        pass
    return inbox


@contextmanager
def arm_inbox(root: Path, subject: str) -> Iterator[Inbox]:
    """Only for authorized first activation. Take the receipt cutoff inside this scope."""
    pins = _portable(root)
    registry = root / "state/devices.sqlite3"
    if os.path.lexists(registry):
        need(_TAG not in os.listxattr(registry, follow_symlinks=False))
        _sources(registry, subject, _database(registry))
    with _allocate(root / "materials", subject):
        inbox = _AccountInbox(root, subject, pins)
        with inbox._connect(readonly=True):
            pass
        yield inbox


@dataclass(frozen=True)
class MaterialSource:
    root: Path

    def account_inbox(self, subject: str):
        return account_inbox(self.root, subject)

    def arm_inbox(self, subject: str):
        return arm_inbox(self.root, subject)

    def originals(self, subject: str, request: OriginalRequest) -> dict:
        # As with receipts, read from disk even when the device radio is off. Do not
        # open a second transaction: _AccountInbox validates sources in _connect.
        pins = _portable(self.root)
        if not os.path.lexists(_route(self.root / "materials", subject)):
            if request.op == "list":
                return {"items": [], "next_before": None}
            raise MaterialRejected("original not found")
        return _AccountInbox(self.root, subject, pins).originals(request, sources=None)

    def receipts(self, subject: str, before: int | None) -> dict:
        # This is independent of the live radio, network socket or recording worker.
        # Recheck the account source set and inbox pins in the read transaction.
        pins = _portable(self.root)
        path = _route(self.root / "materials", subject)
        if not os.path.lexists(path):
            return {"items": [], "next_before": None}
        inbox = _AccountInbox(self.root, subject, pins)
        return inbox.receipt_metadata(
            sources=_sources(inbox._registry, subject, inbox._registry_pin),
            kinds={"recording_audio", "recording_context"},
            before=before,
        )


def bind_material_source(data: Path) -> MaterialSource:
    return MaterialSource(data / "devices")
