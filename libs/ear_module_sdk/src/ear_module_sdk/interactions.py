"""Durable settings and task delivery for one trusted account/module directory."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import secrets
import sqlite3
import stat
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import time_ns
from typing import Any

__all__ = [
    "InteractionCapacity",
    "InteractionConflict",
    "InteractionNotFound",
    "InteractionUnavailable",
    "ModuleInteractions",
]

_DB = "interactions.sqlite3"
_WORKER = "worker.lock"
_JOURNAL = _DB + "-journal"
_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_APPLICATION_ID = 0x45415249  # EARI
_SCHEMA_VERSION = 2
_LOCK_TIMEOUT = 1.0
_MAX_REVISION = 2**53 - 1
_MAX_SETTINGS = 64 * 1024
_MAX_TASK_JSON = 16 * 1024
_MAX_PENDING = 128
_MAX_HISTORY = 4096
_LIST_LIMIT = 100
_MAX_DEPTH = 32
_CLAIM_BYTES = 32
_LEASE_NS = 120 * 10**9

_SCHEMA_V1 = {
    "settings": f"""CREATE TABLE settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL CHECK (revision BETWEEN 1 AND {_MAX_REVISION}),
    defaults TEXT NOT NULL CHECK (length(CAST(defaults AS BLOB)) <= {_MAX_SETTINGS}),
    values_json TEXT NOT NULL CHECK (length(CAST(values_json AS BLOB)) <= {_MAX_SETTINGS})
) STRICT""",
    "jobs": f"""CREATE TABLE jobs (
    seq INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE CHECK (length(request_id) = 36),
    payload_hash BLOB NOT NULL CHECK (length(payload_hash) = 32),
    state TEXT NOT NULL CHECK (state IN ('queued', 'processing', 'succeeded', 'blocked')),
    payload TEXT CHECK (length(CAST(payload AS BLOB)) <= {_MAX_TASK_JSON}),
    result TEXT CHECK (length(CAST(result AS BLOB)) <= {_MAX_TASK_JSON}),
    CHECK ((state = 'queued') = (payload IS NOT NULL)),
    CHECK ((state = 'succeeded') = (result IS NOT NULL))
) STRICT""",
    "jobs_state": "CREATE INDEX jobs_state ON jobs(state, seq)",
}
_REMOTE_SCHEMA = {
    "remote_claims": f"""CREATE TABLE remote_claims (
    seq INTEGER PRIMARY KEY REFERENCES jobs(seq),
    claim_hash BLOB NOT NULL CHECK (length(claim_hash) = {_CLAIM_BYTES}),
    expires_ns INTEGER NOT NULL CHECK (expires_ns > 0)
) STRICT""",
    "jobs_one_processing": (
        "CREATE UNIQUE INDEX jobs_one_processing ON jobs(state) WHERE state = 'processing'"
    ),
}
_SCHEMA = _SCHEMA_V1 | _REMOTE_SCHEMA


class _InteractionError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class InteractionConflict(_InteractionError):
    """The defaults, revision, idempotency key, or claim disagree with stored state."""


class InteractionUnavailable(_InteractionError):
    """The bound store is missing, unsafe, unsupported, or temporarily unavailable."""


class InteractionNotFound(_InteractionError):
    """The request does not exist in this binding."""


class InteractionCapacity(_InteractionError):
    """The JSON size, queue, history, or revision limit was reached."""


def _unavailable() -> InteractionUnavailable:
    return InteractionUnavailable("store_unavailable")


def _encode_object(value: dict[str, Any], limit: int) -> str:
    if type(value) is not dict:
        raise ValueError("expected a JSON object")
    remaining = limit

    def visit(item: Any, depth: int) -> None:
        nonlocal remaining
        if depth > _MAX_DEPTH:
            raise ValueError("JSON nesting too deep")
        kind = type(item)
        # A cheap lower bound prevents traversing huge containers or dumping huge strings.
        remaining -= max(1, len(item)) if kind is str else 1
        if remaining < 0:
            raise InteractionCapacity("json_too_large")
        if kind is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError("JSON object keys must be strings")
                visit(key, depth)
                visit(child, depth + 1)
        elif kind is list:
            for child in item:
                visit(child, depth + 1)
        elif (
            item is None
            or kind is str
            or kind is bool
            or (kind is int and -_MAX_REVISION <= item <= _MAX_REVISION)
            or (kind is float and math.isfinite(item))
        ):
            return
        else:
            raise ValueError("invalid JSON value")

    visit(value, 0)
    encoded = json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    try:
        if len(encoded.encode("utf-8")) > limit:
            raise InteractionCapacity("json_too_large")
    except UnicodeError:
        raise ValueError("invalid JSON Unicode") from None
    return encoded


def _decode_object(data: str, limit: int) -> dict[str, Any]:
    try:
        decoded = json.loads(data)
        if _encode_object(decoded, limit) != data:
            raise ValueError("invalid persisted JSON")
        return decoded
    except (ValueError, TypeError, RecursionError, InteractionCapacity):
        raise _unavailable() from None


def _validate_request_id(request_id: str) -> None:
    if type(request_id) is str and len(request_id) == 36:
        try:
            parsed = uuid.UUID(request_id)
        except ValueError:
            pass
        else:
            if parsed.version in (4, 7) and str(parsed) == request_id:
                return
    raise ValueError("request_id must be a canonical UUIDv4 or UUIDv7")


def _claim_digest(claim_id: str) -> bytes:
    if type(claim_id) is not str or len(claim_id) != _CLAIM_BYTES * 2:
        raise ValueError("invalid claim_id")
    try:
        secret = bytes.fromhex(claim_id)
    except ValueError:
        raise ValueError("invalid claim_id") from None
    if secret.hex() != claim_id:
        raise ValueError("invalid claim_id")
    return hashlib.sha256(secret).digest()


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    # Trusted parents cannot redirect SQLite's pathname as we use it. Allow a sticky
    # shared parent (such as /tmp) only because every child is also checked for ownership.
    if not isinstance(path, Path) or path.anchor != "/" or ".." in path.parts or not path.name:
        raise _unavailable()
    flags = os.O_RDONLY | os.O_DIRECTORY | _FLAGS
    owner = os.geteuid()
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            info = os.fstat(fd)
            if info.st_uid not in (0, owner) or (
                info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            ):
                raise _unavailable()
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != owner or stat.S_IMODE(info.st_mode) != 0o700:
            raise _unavailable()
        yield fd
    finally:
        os.close(fd)


def _check_file(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise _unavailable()


def _exists(directory: int, name: str) -> bool:
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    _check_file(info)
    return True


def _create_file(directory: int, name: str) -> None:
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory)
    try:
        os.fchmod(fd, 0o600)
        os.fsync(fd)
    finally:
        os.close(fd)


def _lock_store(directory: int) -> None:
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise _unavailable() from None
            time.sleep(0.01)
        else:
            return


def _schema(db: sqlite3.Connection) -> dict[str, str]:
    return dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE sql IS NOT NULL"))


def _settings_row(db: sqlite3.Connection) -> sqlite3.Row:
    row = db.execute("SELECT revision, values_json FROM settings WHERE id = 1").fetchone()
    if row is None:
        raise _unavailable()
    return row


def _settings_snapshot(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "revision": row["revision"],
        "values": _decode_object(row["values_json"], _MAX_SETTINGS),
    }


def _job_snapshot(row: sqlite3.Row) -> dict[str, Any]:
    job = {"request_id": row["request_id"], "state": row["state"]}
    if row["result"] is not None:
        job["result"] = _decode_object(row["result"], _MAX_TASK_JSON)
    return job


def _claim_next(db: sqlite3.Connection) -> tuple[int, dict[str, Any]] | None:
    row = db.execute(
        "SELECT seq, request_id, payload, payload_hash FROM jobs "
        "WHERE state = 'queued' ORDER BY seq LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    payload = _decode_object(row["payload"], _MAX_TASK_JSON)
    if hashlib.sha256(row["payload"].encode("utf-8")).digest() != row["payload_hash"]:
        raise _unavailable()
    settings = _settings_snapshot(_settings_row(db))
    # The digest is enough for submit replay detection; drop the claimed input.
    db.execute("UPDATE jobs SET state = 'processing', payload = NULL WHERE seq = ?", (row["seq"],))
    return row["seq"], {"request_id": row["request_id"], "payload": payload, "settings": settings}


class ModuleInteractions:
    """Bind to one operator-provisioned owner-private directory; never route on user input."""

    def __init__(self, directory: Path) -> None:
        try:
            with _open_directory(directory) as fd:
                info = os.fstat(fd)
                self._identity = (info.st_dev, info.st_ino)
        except (OSError, ValueError):
            raise _unavailable() from None
        self._path = directory

    @contextmanager
    def _directory(self) -> Iterator[int]:
        try:
            with _open_directory(self._path) as fd:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != self._identity:
                    raise _unavailable()
                yield fd
        except OSError:
            raise _unavailable() from None

    @contextmanager
    def _database(
        self, directory: int, *, write: bool = False, defaults: str | None = None
    ) -> Iterator[sqlite3.Connection]:
        # A short-lived store lock also serializes journal checks and first initialization.
        # It is never held during module code. The worker lock has a separate lifetime.
        _lock_store(directory)
        try:
            journal = _exists(directory, _JOURNAL)
            if any(_exists(directory, _DB + suffix) for suffix in ("-wal", "-shm")):
                raise _unavailable()
            worker = _exists(directory, _WORKER)
            if not _exists(directory, _DB):
                if defaults is None or journal or worker:
                    raise _unavailable()
                _create_file(directory, _DB)
            uri = (self._path / _DB).as_uri() + "?mode=rw"
            with closing(
                sqlite3.connect(uri, uri=True, timeout=_LOCK_TIMEOUT, autocommit=True)
            ) as db:
                db.row_factory = sqlite3.Row
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * _MAX_SETTINGS)
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                    raise _unavailable()
                db.execute("PRAGMA synchronous=EXTRA")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                application = db.execute("PRAGMA application_id").fetchone()[0]
                schema = _schema(db)
                if defaults is not None and (version, application, schema) == (0, 0, {}):
                    if not worker:
                        _create_file(directory, _WORKER)
                    for ddl in _SCHEMA.values():
                        db.execute(ddl)
                    db.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                    db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                    db.execute("INSERT INTO settings VALUES (1, 1, ?, ?)", (defaults, defaults))
                else:
                    if not worker or application != _APPLICATION_ID:
                        raise _unavailable()
                    upgrade = defaults is not None and (version, schema) == (1, _SCHEMA_V1)
                    if not upgrade and (version, schema) != (_SCHEMA_VERSION, _SCHEMA):
                        raise _unavailable()
                    if defaults is not None:
                        row = db.execute("SELECT defaults FROM settings WHERE id = 1").fetchone()
                        if row is None:
                            raise _unavailable()
                        if row[0] != defaults:
                            raise InteractionConflict("defaults_mismatch")
                    if upgrade:
                        for ddl in _REMOTE_SCHEMA.values():
                            db.execute(ddl)
                        db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                yield db
                db.execute("COMMIT")
            if defaults is not None:
                os.fsync(directory)
        except (OSError, sqlite3.Error):
            raise _unavailable() from None
        finally:
            fcntl.flock(directory, fcntl.LOCK_UN)

    def initialize(self, defaults: dict[str, Any]) -> None:
        """Create the store, or verify defaults and upgrade a matching existing store."""
        initial = _encode_object(defaults, _MAX_SETTINGS)
        with (
            self._directory() as directory,
            self._database(directory, write=True, defaults=initial),
        ):
            pass

    def settings(self) -> dict[str, Any]:
        with self._directory() as directory, self._database(directory) as db:
            return _settings_snapshot(_settings_row(db))

    def update_settings(self, expected_revision: int, values: dict[str, Any]) -> dict[str, Any]:
        """Compare and swap a complete, caller-validated setting object."""
        if type(expected_revision) is not int or not 1 <= expected_revision <= _MAX_REVISION:
            raise ValueError("invalid expected_revision")
        encoded = _encode_object(values, _MAX_SETTINGS)
        with self._directory() as directory, self._database(directory, write=True) as db:
            current = _settings_row(db)
            if current["revision"] != expected_revision:
                raise InteractionConflict("revision_mismatch")
            if current["values_json"] == encoded:
                return _settings_snapshot(current)
            if expected_revision == _MAX_REVISION:
                raise InteractionCapacity("revision_exhausted")
            revision = expected_revision + 1
            db.execute(
                "UPDATE settings SET revision = ?, values_json = ? WHERE id = 1",
                (revision, encoded),
            )
            return {"revision": revision, "values": _decode_object(encoded, _MAX_SETTINGS)}

    def submit(self, request_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Enqueue a task, or return the existing state if its request/payload match."""
        _validate_request_id(request_id)
        encoded = _encode_object(payload, _MAX_TASK_JSON)
        digest = hashlib.sha256(encoded.encode("utf-8")).digest()
        with self._directory() as directory, self._database(directory, write=True) as db:
            current = db.execute(
                "SELECT request_id, state, result, payload_hash FROM jobs WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if current is not None:
                if current["payload_hash"] != digest:
                    raise InteractionConflict("request_id_conflict")
                return _job_snapshot(current)
            if db.execute("SELECT count(*) FROM jobs").fetchone()[0] >= _MAX_HISTORY:
                raise InteractionCapacity("history_full")
            pending = db.execute(
                "SELECT count(*) FROM jobs WHERE state IN ('queued', 'processing')"
            ).fetchone()[0]
            if pending >= _MAX_PENDING:
                raise InteractionCapacity("queue_full")
            db.execute(
                "INSERT INTO jobs (request_id, state, payload_hash, payload) "
                "VALUES (?, 'queued', ?, ?)",
                (request_id, digest, encoded),
            )
            return {"request_id": request_id, "state": "queued"}

    def jobs(self) -> list[dict[str, Any]]:
        """Return at most 100 summaries (newest submissions first), without results or inputs."""
        with self._directory() as directory, self._database(directory) as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT request_id, state FROM jobs ORDER BY seq DESC LIMIT ?", (_LIST_LIMIT,)
                )
            ]

    def job(self, request_id: str) -> dict[str, Any]:
        """Read one task by its canonical request ID, including the caller-visible result."""
        _validate_request_id(request_id)
        with self._directory() as directory, self._database(directory) as db:
            row = db.execute(
                "SELECT request_id, state, result FROM jobs WHERE request_id = ?", (request_id,)
            ).fetchone()
            if row is None:
                raise InteractionNotFound("job_not_found")
            return _job_snapshot(row)

    @contextmanager
    def _worker_lock(self, directory: int) -> Iterator[bool]:
        fd = os.open(_WORKER, os.O_RDONLY | _FLAGS, dir_fd=directory)
        try:
            _check_file(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    @staticmethod
    def _start_job(db: sqlite3.Connection) -> tuple[int, dict[str, Any]] | None:
        # Called with both the worker lock and BEGIN IMMEDIATE held. The worker lock
        # rules out a live local handler; the DB lease guards a live remote claim.
        now = time_ns()
        if (
            db.execute(
                "SELECT 1 FROM jobs JOIN remote_claims USING (seq) "
                "WHERE state = 'processing' AND expires_ns > ?",
                (now,),
            ).fetchone()
            is not None
        ):
            return None
        # An abandoned local claim or expired remote claim has an unknown outcome.
        db.execute("UPDATE jobs SET state = 'blocked' WHERE state = 'processing'")
        db.execute("DELETE FROM remote_claims WHERE expires_ns <= ?", (now,))
        return _claim_next(db)

    def claim_remote(self) -> dict[str, Any] | None:
        """Hand off one queued job, or return None if busy or idle. Owner side only."""
        with self._directory() as directory, self._worker_lock(directory) as acquired:
            if not acquired:
                return None
            with self._database(directory, write=True) as db:
                started = self._start_job(db)
                if started is None:
                    return None
                seq, claim = started
                claim_id = secrets.token_hex(_CLAIM_BYTES)
                db.execute(
                    "INSERT INTO remote_claims (seq, claim_hash, expires_ns) VALUES (?, ?, ?)",
                    (seq, _claim_digest(claim_id), time_ns() + _LEASE_NS),
                )
                return claim | {"claim_id": claim_id}

    def complete_remote(
        self, request_id: str, claim_id: str, result: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Finish an unexpired handoff, or replay its identical outcome without writing."""
        _validate_request_id(request_id)
        digest = _claim_digest(claim_id)
        encoded = None if result is None else _encode_object(result, _MAX_TASK_JSON)
        state = "blocked" if encoded is None else "succeeded"
        with self._directory() as directory, self._database(directory, write=True) as db:
            row = db.execute(
                "SELECT seq, request_id, state, result, claim_hash, expires_ns "
                "FROM jobs JOIN remote_claims USING (seq) WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if (
                row is None
                or not secrets.compare_digest(digest, row["claim_hash"])
                or time_ns() >= row["expires_ns"]
            ):
                raise InteractionConflict("claim_denied")
            if row["state"] == state and row["result"] == encoded:
                return _job_snapshot(row)
            if row["state"] != "processing":
                raise InteractionConflict("claim_denied")
            row = db.execute(
                "UPDATE jobs SET state = ?, result = ? WHERE seq = ? "
                "RETURNING request_id, state, result",
                (state, encoded, row["seq"]),
            ).fetchone()
            if row is None:
                raise _unavailable()
            return _job_snapshot(row)

    def run_once(
        self, handler: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Claim one task, then run the handler without an open DB connection/transaction."""
        if not callable(handler):
            raise ValueError("handler must be callable")
        with self._directory() as directory, self._worker_lock(directory) as acquired:
            if not acquired:
                return None
            return self._run_locked(directory, handler)

    def _run_locked(
        self,
        directory: int,
        handler: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        with self._database(directory, write=True) as db:
            started = self._start_job(db)
            if started is None:
                return None
            seq, claim = started
        try:
            result = _encode_object(
                handler(claim["request_id"], claim["payload"], claim["settings"]), _MAX_TASK_JSON
            )
            state = "succeeded"
        except Exception:
            # Do not return/log exception details or automatically repeat uncertain effects.
            result, state = None, "blocked"
        with self._database(directory, write=True) as db:
            row = db.execute(
                "UPDATE jobs SET state = ?, result = ? "
                "WHERE seq = ? AND state = 'processing' "
                "RETURNING request_id, state, result",
                (state, result, seq),
            ).fetchone()
            if row is None:
                raise _unavailable()
            return _job_snapshot(row)
