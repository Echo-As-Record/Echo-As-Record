"""Private persistent registry. SDK trust alone never grants Ear account access."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


class ExchangeError(Exception):
    """Sanitized application error safe for the API or a remote peer."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def issue_device_id(device_type: str) -> str:
    # Every previous service issued uuid4().hex. Keep those IDs opaque and
    # unchanged; the desktop namespace cannot overlap any legacy issuance.
    if device_type == "phone":
        return uuid4().hex
    if device_type == "desktop":
        return "desktop_" + uuid4().hex
    raise ExchangeError("invalid_request")


def device_type_for(device_id: str) -> str:
    if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device_id):
        raise ExchangeError("unavailable")
    if device_id.startswith("desktop_"):
        if not re.fullmatch(r"desktop_[0-9a-f]{32}", device_id):
            raise ExchangeError("unavailable")
        return "desktop"
    return "phone"


def material_source(device_id: str) -> str:
    return f"{device_type_for(device_id)}:{device_id}"


@dataclass(frozen=True, slots=True)
class Device:
    device_id: str
    endpoint_id: str
    account: str
    name: str
    paired_at: int

    def view(self) -> dict[str, str | int]:
        return {
            "device_id": self.device_id,
            "device_type": device_type_for(self.device_id),
            "endpoint_id": self.endpoint_id,
            "name": self.name,
            "paired_at": self.paired_at,
        }


def private_directory(path: Path, *, create: bool = False) -> None:
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("device exchange requires a physical absolute path")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o777 != 0o700
    ):
        raise ValueError("device exchange requires an owned 0700 directory")


def private_file(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o777 != 0o600
        or info.st_nlink != 1
    ):
        raise ValueError("device exchange requires an owned 0600 file")


class Registry:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "devices.sqlite3"
        try:
            with suppress(FileExistsError):
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with self.connect() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(self.SCHEMA)
                # Seed a legacy (device-only) registry once. Never reset an existing
                # settings store if its singleton row or secret is missing.
                if not db.execute(
                    "SELECT 1 FROM sqlite_schema "
                    "WHERE name IN ('exchange_admin_v1','exchange_secret_v1')"
                ).fetchone():
                    db.executescript(
                        "BEGIN IMMEDIATE;\n"
                        + self.ADMIN_SCHEMA
                        + "INSERT INTO exchange_admin_v1 (id,revision,pairing,override) "
                        "VALUES (1,0,1,0); COMMIT;"
                    )
        except (OSError, sqlite3.Error, ValueError):
            raise ExchangeError("unavailable") from None

    SCHEMA = """
                    CREATE TABLE IF NOT EXISTS exchange_devices_v1 (
                        device_id TEXT PRIMARY KEY,
                        endpoint_id TEXT NOT NULL UNIQUE,
                        account TEXT NOT NULL,
                        name TEXT NOT NULL,
                        paired_at INTEGER NOT NULL,
                        revoked_at INTEGER
                    );
                    CREATE INDEX IF NOT EXISTS exchange_account_v1
                        ON exchange_devices_v1(account, revoked_at);
    """

    # Keep the original CREATE text: purge verifies SQLite's exact schema,
    # including pre-upgrade registries which already contain admin settings.
    ADMIN_SCHEMA = """
                    CREATE TABLE exchange_admin_v1 (
                        id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL,
                        pairing INTEGER NOT NULL CHECK(pairing IN (0,1)),
                        override INTEGER NOT NULL CHECK(override IN (0,1)),
                        url TEXT, port INTEGER,
                        token_ref TEXT CHECK(token_ref IN ('operator','deployment'))
                    );
                    CREATE TABLE exchange_secret_v1 (
                        ref TEXT PRIMARY KEY CHECK(ref='operator'), token TEXT NOT NULL
                    );
    """

    def purge_endpoints(
        self, account: str, *, erase: tuple[str, ...] | None = None
    ) -> tuple[str, ...]:
        # Includes revoked devices. Unknown triggers/tables could change the
        # effect of a scoped DELETE, so do not issue it against a different layout.
        schema = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        with closing(sqlite3.connect(":memory:")) as expected:
            expected.executescript(self.SCHEMA + self.ADMIN_SCHEMA)
            signature = expected.execute(schema).fetchall()
        with self.connect() as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN" if erase is None else "BEGIN IMMEDIATE")
            if db.execute(schema).fetchall() != signature:
                raise ExchangeError("unavailable")
            peers = tuple(
                row[0]
                for row in db.execute(
                    "SELECT endpoint_id FROM exchange_devices_v1 "
                    "WHERE account=? ORDER BY endpoint_id",
                    (account,),
                )
            )
            if erase is not None:
                if erase != peers:
                    raise ExchangeError("unavailable")
                db.execute("DELETE FROM exchange_devices_v1 WHERE account=?", (account,))
            return peers

    @contextmanager
    def connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            private_directory(self.root)
            private_file(self.path)
            mode = "ro" if readonly else "rw"
            with closing(
                sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=1)
            ) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA synchronous=FULL")
                yield db
        except (OSError, sqlite3.Error, ValueError):
            raise ExchangeError("unavailable") from None

    def endpoint(self, endpoint_id: str, *, include_revoked: bool = False) -> Device | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT device_id,endpoint_id,account,name,paired_at FROM exchange_devices_v1 "
                "WHERE endpoint_id=? AND (revoked_at IS NULL OR ?)",
                (endpoint_id, include_revoked),
            ).fetchone()
        return Device(*row) if row else None

    def activate(self, device: Device) -> None:
        with self.connect() as db, db:
            cursor = db.execute(
                "INSERT INTO exchange_devices_v1 VALUES (?,?,?,?,?,NULL) "
                "ON CONFLICT(endpoint_id) DO UPDATE SET name=excluded.name, "
                "paired_at=excluded.paired_at, revoked_at=NULL "
                "WHERE account=excluded.account AND device_id=excluded.device_id",
                (
                    device.device_id,
                    device.endpoint_id,
                    device.account,
                    device.name,
                    device.paired_at,
                ),
            )
            if cursor.rowcount != 1:
                raise ExchangeError("forbidden")

    def material_sources(self, account: str) -> set[str]:
        # Revocation ends upload authority, not ownership of previously received materials.
        with self.connect(readonly=True) as db:
            return {
                material_source(row[0])
                for row in db.execute(
                    "SELECT device_id FROM exchange_devices_v1 WHERE account=?", (account,)
                )
            }

    def devices(self, account: str) -> list[Device]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT device_id,endpoint_id,account,name,paired_at FROM exchange_devices_v1 "
                "WHERE account=? AND revoked_at IS NULL ORDER BY paired_at, device_id",
                (account,),
            ).fetchall()
        return [Device(*row) for row in rows]

    def revoke(self, account: str, device_id: str, now: int) -> str | None:
        with self.connect() as db, db:
            row = db.execute(
                "UPDATE exchange_devices_v1 SET revoked_at=? "
                "WHERE account=? AND device_id=? AND revoked_at IS NULL RETURNING endpoint_id",
                (now, account, device_id),
            ).fetchone()
        return row[0] if row else None
