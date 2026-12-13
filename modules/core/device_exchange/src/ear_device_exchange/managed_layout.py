"""Durable ownership manifest of a *fresh, explicitly pinned* managed worker.

The installer pins the empty generation record's inode in the read-only configuration.
Only the profile-lock owner appends records. A crash between allocation and fsync may
require operator recovery; it must never authorize adoption, reset or a false absence.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, cast

from ear_materials import Inbox
from pydantic import BaseModel, ConfigDict, Field

from ear_device_exchange.registry import (
    ExchangeError,
    Registry,
    material_source,
    private_directory,
    private_file,
)
from ear_device_exchange.retention import _check_staging, inspect_peers

if TYPE_CHECKING:
    from ear_device_exchange.service import DeviceExchange

_U64 = Annotated[int, Field(strict=True, ge=0, lt=2**64)]
type Identity = tuple[int, int]
_TAG = "user.ear-device-generation-v1"


class PurgeRoots(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    state: tuple[_U64, _U64]
    materials: tuple[_U64, _U64]
    layout: tuple[_U64, _U64]


def need(ok: object) -> None:
    if not ok:
        raise ExchangeError("unavailable")


def identity(path: Path) -> Identity:
    info = path.lstat()
    return info.st_dev, info.st_ino


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _digest(subject: str) -> str:
    return hashlib.sha256(subject.encode("ascii")).hexdigest()


class _ExistingInbox(Inbox):
    """Do not run Inbox's create/seed/migrate constructor when reopening evidence."""

    def __init__(
        self, path: Path, pins: list[list[int]], tag: bytes, sources: set[str] | None = None
    ) -> None:
        self.root, self._binding, self._pins = path, None, pins
        self._sources, self._tag = sources, tag

    @contextmanager
    def _connect(
        self, *, initialize: bool = False, readonly: bool = False
    ) -> Iterator[sqlite3.Connection]:
        need(not initialize and _route_pins(self.root, self._tag) == self._pins)
        with super()._connect(readonly=readonly) as db:
            need(_route_pins(self.root, self._tag) == self._pins)
            if self._sources is not None:
                need(
                    all(
                        row[0] in self._sources
                        for row in db.execute("SELECT DISTINCT source FROM materials_v1")
                    )
                )
            yield db


def _route_pins(path: Path, tag: bytes) -> list[list[int]]:
    private_directory(path)
    db = path / "materials.sqlite3"
    private_file(db)
    need(os.getxattr(db, _TAG, follow_symlinks=False) == tag)
    return [list(identity(path)), list(identity(db))]


_CORE = (
    "exchange.lock",
    "devices.sqlite3",
    "sdk",
    "sdk/.listener.sqlite3",
    "sdk/device.key",
    "sdk/trust.sqlite3",
    "incoming",
)
_TRUST_SCHEMA = (
    "CREATE TABLE local_identity (id TEXT PRIMARY KEY);"
    "CREATE TABLE trusted (id TEXT PRIMARY KEY, name TEXT NOT NULL);"
)
_SCHEMA = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"


def _check_schema(path: Path, schema: str) -> None:
    with (
        closing(sqlite3.connect(":memory:")) as expected,
        closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db,
    ):
        expected.executescript(schema)
        db.execute("PRAGMA trusted_schema=OFF")
        need(db.execute(_SCHEMA).fetchall() == expected.execute(_SCHEMA).fetchall())


class ManagedLayout:
    def __init__(
        self,
        state: Path,
        materials: Path,
        pins: PurgeRoots,
        generation: str,
        check_config: Callable[[], None],
    ) -> None:
        self.state, self.materials, self.pins, self.generation = state, materials, pins, generation
        self.manifest = state / "purge-layout.json"
        self.check_config = check_config
        self._lock = threading.RLock()  # Route allocation and purge proof run on distinct threads.
        self._core: dict | None = None
        self._routes: dict[str, list[list[int]]] = {}
        self._stamp: tuple[int, int] | None = None

    def _anchors(self) -> None:
        self.check_config()
        for path, expected in (
            (self.state, self.pins.state),
            (self.materials, self.pins.materials),
            (self.manifest, self.pins.layout),
        ):
            (private_file if path == self.manifest else private_directory)(path)
            need(identity(path) == expected)

    def _read(self) -> tuple[dict | None, dict]:
        self._anchors()
        with self.manifest.open("rb") as stream:
            need(os.path.samestat(os.fstat(stream.fileno()), self.manifest.lstat()))

            def records():
                while raw := stream.readline(2048):
                    need(raw.endswith(b"\n"))

                    def unique(pairs):
                        result = dict(pairs)
                        need(len(result) == len(pairs))
                        return result

                    yield json.loads(raw, object_pairs_hook=unique)

            rows = records()
            genesis = next(rows, None)
            need(
                type(genesis) is dict
                and genesis == {"version": 1, "generation": self.generation}
                and type(genesis["version"]) is int
            )
            first = next(rows, None)
            core = None
            routes = {}
            if first is not None:
                need(type(first) is dict and set(first) == {"core"} and type(first["core"]) is dict)
                core = cast(dict, first["core"])
                for row in rows:
                    need(type(row) is dict and set(row) == {"route", "pins"})
                    key = row["route"]
                    need(
                        isinstance(key, str)
                        and re.fullmatch(r"[0-9a-f]{64}", key)
                        and key not in routes
                    )
                    routes[key] = row["pins"]
            return core, routes

    def _append(self, obj: dict) -> None:
        data = json.dumps(obj, separators=(",", ":")).encode("ascii") + b"\n"
        fd = os.open(self.manifest, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            need(
                (st.st_dev, st.st_ino) == self.pins.layout
                and (st.st_size, st.st_ctime_ns) == self._stamp
            )
            need(os.write(fd, data) == len(data))
            os.fsync(fd)
            st = os.fstat(fd)
            self._stamp = st.st_size, st.st_ctime_ns
        finally:
            os.close(fd)

    def _core_pins(self) -> dict:
        need(
            {p.name for p in self.state.iterdir()}
            <= {
                "exchange.lock",
                "devices.sqlite3",
                "devices.sqlite3-wal",
                "devices.sqlite3-shm",
                "purge-layout.json",
                "sdk",
                "incoming",
            }
        )
        need(
            {p.name for p in (self.state / "sdk").iterdir()}
            <= {
                "device.key",
                "trust.sqlite3",
                ".listener.sqlite3",
                ".listener.sqlite3-journal",
                "trust.sqlite3-journal",
            }
        )
        for extra in (
            "devices.sqlite3-wal",
            "devices.sqlite3-shm",
            "sdk/trust.sqlite3-journal",
            "sdk/.listener.sqlite3-journal",
        ):
            if os.path.lexists(self.state / extra):
                private_file(self.state / extra)
        core = {}
        for key in _CORE:
            path = self.state / key
            (private_directory if key in {"sdk", "incoming"} else private_file)(path)
            core[key] = list(identity(path))
        with closing(
            sqlite3.connect(
                (self.state / "sdk/trust.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=1
            )
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            local = db.execute("SELECT id FROM local_identity LIMIT 2").fetchall()
            need(
                len(local) == 1
                and isinstance(local[0][0], str)
                and re.fullmatch(r"[0-9a-f]{64}", local[0][0])
            )
            core["endpoint_id"] = local[0][0]
        return core

    def _tag(self, kind: str) -> bytes:
        # Owner xattrs survive legitimate SQLite writes, not unlink/inode reuse.
        # They supplement (not replace) the read-only config pins and append-only
        # ownership manifest; an unsupported filesystem fails closed.
        return (self.generation + ":" + kind).encode("ascii")

    def _stamp_files(self, entries: dict[str, Path], *, first: bool) -> None:
        for role, path in entries.items():
            tag = self._tag(role)
            if first:
                os.setxattr(path, _TAG, tag, flags=os.XATTR_CREATE, follow_symlinks=False)
            need(os.getxattr(path, _TAG, follow_symlinks=False) == tag)

    def _validate_routes(self, routes: dict) -> None:
        need({p.name for p in self.materials.iterdir()} == set(routes))
        for key, pins in routes.items():
            need(pins == _route_pins(self.materials / key, self._tag(key)))

    def _validate_core(self, expected: dict) -> None:
        need(self._core_pins() == expected)
        self._stamp_files(self._core_files(), first=False)
        _check_schema(self.state / "devices.sqlite3", Registry.SCHEMA + Registry.ADMIN_SCHEMA)
        _check_schema(self.state / "sdk/trust.sqlite3", _TRUST_SCHEMA)

    def _core_files(self) -> dict[str, Path]:
        return {
            k: self.state / k for k in ("devices.sqlite3", "sdk/device.key", "sdk/trust.sqlite3")
        }

    def before_start(self) -> None:
        # Called under exchange.lock, BEFORE registry/SDK constructors can recreate a missing DB.
        self._core, self._routes = self._read()
        self._validate_routes(self._routes)
        if self._core is None:
            need({p.name for p in self.state.iterdir()} == {self.manifest.name, "exchange.lock"})
        else:
            self._validate_core(self._core)
        # Even if every child is lost and the manifest is truncated back to its
        # installer header, these initialized roots cannot pass first-start again.
        self._stamp_files(
            {"state": self.state, "materials": self.materials, "layout": self.manifest},
            first=self._core is None,
        )
        st = self.manifest.lstat()
        self._stamp = st.st_size, st.st_ctime_ns

    def started(self, exchange: DeviceExchange) -> None:
        self._anchors()
        core = self._core_pins()
        if self._core is None:
            self._stamp_files(self._core_files(), first=True)
        self._validate_core(core)
        need(core["endpoint_id"] == exchange._server.endpoint_id)
        if self._core is None:
            for path in (self.state / "sdk", self.state):
                _sync_directory(path)
            self._append({"core": core})
            self._core = core
        need(core == self._core)
        # A restart discards transport staging, but never recursively remove an
        # unattributed or malformed subtree while starting a purge-capable generation.
        inspect_peers(exchange, "")
        for folder in exchange._incoming.iterdir():
            _check_staging(exchange._incoming, folder.name)

    def material_root(self, subject: str) -> Path | None:
        """Verify a previously allocated route without bootstrapping one on a read."""
        key = _digest(subject)
        path = self.materials / key
        with self._lock:
            self._anchors()
            need(self._core is not None)
            if key not in self._routes:
                need(not os.path.lexists(path))
                return None
            need(_route_pins(path, self._tag(key)) == self._routes[key])
            return path

    def route(self, subject: str) -> Inbox:
        key = _digest(subject)
        path = self.materials / key
        with self._lock:
            need(self._core is not None and identity(self.materials) == self.pins.materials)
            if key not in self._routes:
                self._anchors()
                need(not os.path.lexists(path))
                path.mkdir(mode=0o700)
                Inbox(path)  # Only first allocation can initialize an empty DB.
                self._stamp_files({key: path / "materials.sqlite3"}, first=True)
                pins = _route_pins(path, self._tag(key))
                _sync_directory(path)
                _sync_directory(self.materials)
                self._append({"route": key, "pins": pins})
                self._routes[key] = pins
            pins = self._routes[key]
            need(_route_pins(path, self._tag(key)) == pins)
            return _ExistingInbox(path, pins, self._tag(key))

    def target(self, subject: str) -> tuple[dict, list | None, Inbox | None]:
        with self._lock:
            core, routes = self._read()
            self._stamp_files(
                {"state": self.state, "materials": self.materials, "layout": self.manifest},
                first=False,
            )
            need(core is not None and core == self._core and routes == self._routes)
            assert core is not None
            self._validate_core(core)
            self._validate_routes(routes)
            key = _digest(subject)
            pins = routes.get(key)
            # Only sources strictly assigned by the verified registry (including revoked
            # peers) may appear in this route. Keep registry rows until materials are gone.
            with closing(
                sqlite3.connect(
                    (self.state / "devices.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=1
                )
            ) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                sources = {
                    material_source(row[0])
                    for row in db.execute(
                        "SELECT device_id FROM exchange_devices_v1 WHERE account=?", (subject,)
                    )
                }
            return (
                core,
                pins,
                _ExistingInbox(self.materials / key, pins, self._tag(key), sources)
                if pins
                else None,
            )
