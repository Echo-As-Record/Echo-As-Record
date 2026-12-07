"""Retention for an exclusively routed, unbound device-exchange material inbox.

The caller owns the route, validates the exact pending deletion under its lifecycle
lock and fences ingress. Never unlink a live SQLite inode or discard an unknown
remote delivery. This is not an operation on account-shared or bound inboxes.
"""

import sqlite3
from contextlib import ExitStack, closing
from functools import cache

from ear_materials.inbox import _SCHEMA, Inbox, _schema_signature, _secure_file
from ear_materials.policy import MaterialUnavailable


@cache
def _unbound_schema():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_SCHEMA)
        return _schema_signature(db)


def device_materials_empty(inbox: Inbox, target: str, *, remove: bool) -> bool:
    if inbox._binding is not None:
        raise MaterialUnavailable("bound material inbox is not a device route")
    # Hold the same locks as the local material dispatcher, not simply a SQLite
    # write reservation: the local handler may still be using an open payload.
    targets = {target, "recording_context_archive"}
    allowed_files = {
        "materials.sqlite3",
        "materials.sqlite3-wal",
        "materials.sqlite3-shm",
        *(f"worker-{t}.lock" for t in targets),
    }
    for path in inbox.root.iterdir():
        if path.name not in allowed_files:
            raise MaterialUnavailable("unknown data in device inbox")
        # SQLite may remove its temporary WAL/SHM after directory enumeration.
        try:
            _secure_file(path.lstat())
        except FileNotFoundError:
            if path.name not in {"materials.sqlite3-wal", "materials.sqlite3-shm"}:
                raise
    with ExitStack() as locks:
        if remove and not all(locks.enter_context(inbox._worker_lock(t)) for t in sorted(targets)):
            raise MaterialUnavailable("material delivery in progress")
        with inbox._connect() as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE" if remove else "BEGIN")
            if _schema_signature(db) != _unbound_schema():
                raise MaterialUnavailable("unrecognized device inbox schema")
            if any(
                row[0] not in targets
                for row in db.execute("SELECT DISTINCT target FROM materials_v1")
            ):
                raise MaterialUnavailable("device inbox has an unverified delivery target")
            if db.execute(
                "SELECT 1 FROM material_remote_claims_v1 c LEFT JOIN materials_v1 m "
                "ON m.id=c.receipt_id WHERE m.state IS NOT 'dispatched' LIMIT 1"
            ).fetchone():
                raise MaterialUnavailable("unconfirmed material delivery")
            if remove:
                db.execute("DELETE FROM material_remote_claims_v1")
                db.execute("DELETE FROM materials_v1")
                db.execute("DELETE FROM material_tick_nonces_v1")
                # Preserve the anti-rollback clock and the route's empty database.
            return not any(
                db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
                for table in (
                    "materials_v1",
                    "material_remote_claims_v1",
                    "material_tick_nonces_v1",
                )
            )
