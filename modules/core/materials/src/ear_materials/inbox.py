"""Single-host, durable queue. Delivery is replayable, not exactly once."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import BinaryIO, Literal, cast
from uuid import UUID, uuid4

from ear_contracts.source_material import IDENTIFIER, KIND, MAX_MATERIAL_BYTES, Material

from ear_materials.context_archive import MAX_CONTEXT_BYTES, validate_context
from ear_materials.originals import DEVICE_ORIGINALS, OriginalRequest, OriginalScope
from ear_materials.policy import (
    InvalidPayload,
    MaterialConflict,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
    Route,
)

_CHUNK = 256 << 10
_MAX_TICKETS = 4096
_SCHEMA = """
CREATE TABLE IF NOT EXISTS materials_v1 (
  seq INTEGER PRIMARY KEY,
  id TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  kind TEXT NOT NULL,
  material_id TEXT NOT NULL,
  metadata TEXT NOT NULL,
  target TEXT NOT NULL,
  size INTEGER NOT NULL,
  limit_bytes INTEGER NOT NULL,
  digest TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('accepted','dispatched','rejected')),
  payload BLOB,
  UNIQUE (source, kind, material_id)
);
CREATE INDEX IF NOT EXISTS materials_v1_dispatch ON materials_v1(target, state, seq);
CREATE TABLE IF NOT EXISTS material_remote_claims_v1 (
  receipt_id TEXT PRIMARY KEY NOT NULL,
  token_digest BLOB NOT NULL CHECK(length(token_digest) = 32)
);
CREATE TABLE IF NOT EXISTS material_tick_clock_v1 (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  observed INTEGER NOT NULL
);
INSERT OR IGNORE INTO material_tick_clock_v1 VALUES (1, 0);
CREATE TABLE IF NOT EXISTS material_tick_nonces_v1 (
  operation_digest BLOB PRIMARY KEY NOT NULL,
  expires INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS material_tick_expiration_v1 ON material_tick_nonces_v1(expires);
"""


@dataclass(frozen=True, slots=True)
class Receipt:
    id: str
    state: str
    duplicate: bool


@dataclass(frozen=True, slots=True)
class Delivery:
    id: str
    source: str
    target: str
    material: Material


def _secure_file(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise MaterialUnavailable("unsafe materials file")


_BOUND_SCHEMA = """
CREATE TABLE material_binding_v1 (
  singleton INTEGER PRIMARY KEY CHECK(singleton=1),
  binding TEXT NOT NULL
);
"""


def _schema_signature(db: sqlite3.Connection) -> tuple[tuple, ...]:
    return tuple(
        tuple(row)
        for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name")
    )


@cache
def _expected_schema(*, bound: bool = True) -> tuple[tuple, ...]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_SCHEMA + (_BOUND_SCHEMA if bound else ""))
        return _schema_signature(db)


class Inbox:
    _sources_verified = False
    _original_scope = DEVICE_ORIGINALS
    _binding: str | None
    _existing_files: tuple[os.stat_result, os.stat_result] | None = None

    def __init__(self, root: Path, *, original_scope: OriginalScope = DEVICE_ORIGINALS) -> None:
        self._original_scope = original_scope
        self.root = root
        self._binding = None
        self._check_root()
        with self._connect() as db:
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
            except sqlite3.Error:
                raise MaterialUnavailable("material inbox unavailable") from None

    @classmethod
    def _bound(cls, root: Path, binding: str) -> Inbox:
        if (
            not isinstance(binding, str)
            or not 1 <= len(binding) <= 256
            or not binding.isprintable()
            or not binding.strip()
        ):
            raise ValueError("invalid material inbox binding")
        inbox = cls.__new__(cls)
        inbox.root = root
        inbox._binding = binding
        return inbox

    @classmethod
    def initialize_bound(cls, root: Path, binding: str) -> Inbox:
        """Exclusively provision a new database. Partial initialization is never retried."""
        inbox = cls._bound(root, binding)
        with inbox._connect(initialize=True) as db, db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise MaterialUnavailable("cannot initialize bound material inbox")
            db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + _BOUND_SCHEMA)
            db.execute("INSERT INTO material_binding_v1 VALUES (1, ?)", (binding,))
            inbox._verify_bound(db)
        return inbox

    @classmethod
    def open_bound(cls, root: Path, binding: str) -> Inbox:
        """Open only an existing, intact database, revalidating on every connection."""
        inbox = cls._bound(root, binding)
        with inbox._connect():
            pass
        return inbox

    @classmethod
    def open_existing(
        cls, root: Path, *, original_scope: OriginalScope = DEVICE_ORIGINALS
    ) -> Inbox:
        """Open an existing unbound inbox, without initialization or migration."""
        inbox = cls.__new__(cls)
        inbox.root, inbox._binding = root, None
        inbox._original_scope = original_scope
        inbox._check_root()
        try:
            inbox._existing_files = root.lstat(), inbox._path.lstat()
        except OSError:
            raise MaterialUnavailable("material inbox unavailable") from None
        with inbox._connect(readonly=True):
            pass
        return inbox

    def _verify_bound(self, db: sqlite3.Connection) -> None:
        # Offline mapped-account purge passes its own immutable read-only connection.
        if self._binding is None:
            raise MaterialUnavailable("missing material inbox binding")
        self._verify_existing(db)

    def _verify_existing(self, db: sqlite3.Connection) -> None:
        if _schema_signature(db) != _expected_schema(bound=self._binding is not None):
            raise MaterialUnavailable("invalid material inbox schema")
        if self._binding is not None:
            rows = db.execute("SELECT singleton,binding FROM material_binding_v1").fetchall()
            if len(rows) != 1 or tuple(rows[0]) != (1, self._binding):
                raise MaterialUnavailable("material inbox binding mismatch")
        clock = db.execute("SELECT singleton,observed FROM material_tick_clock_v1").fetchall()
        if len(clock) != 1 or clock[0][0] != 1 or type(clock[0][1]) is not int or clock[0][1] < 0:
            raise MaterialUnavailable("invalid material inbox clock")

    @property
    def _path(self) -> Path:
        return self.root / "materials.sqlite3"

    def _check_root(self) -> None:
        try:
            if not self.root.is_absolute() or self.root.resolve(strict=True) != self.root:
                raise ValueError
            info = self.root.stat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700
            ):
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            raise MaterialUnavailable("materials inbox must be a private directory") from None

    @contextmanager
    def _connect(
        self, *, initialize: bool = False, readonly: bool = False
    ) -> Iterator[sqlite3.Connection]:
        self._check_root()
        try:
            # Do not open/close a separate fd of an existing DB: doing so may release
            # POSIX locks held by SQLite on other connections in this process.
            flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR
            pins = self._existing_files
            if readonly or pins is not None or (self._binding is not None and not initialize):
                for ext in ("-wal", "-shm", "-journal"):
                    with suppress(FileNotFoundError):
                        _secure_file(Path(str(self._path) + ext).lstat())
            elif initialize:
                # Never replay stray journals into a newly created account database.
                if any(
                    os.path.lexists(str(self._path) + ext) for ext in ("-wal", "-shm", "-journal")
                ):
                    raise MaterialUnavailable("bound material inbox already exists")
                os.close(os.open(self._path, flags, 0o600))
            elif self._binding is None and not os.path.lexists(self._path):
                with suppress(FileExistsError):
                    os.close(os.open(self._path, flags, 0o600))
            before = self._path.lstat()
            _secure_file(before)
            if pins is not None and not (
                os.path.samestat(pins[0], self.root.lstat()) and os.path.samestat(pins[1], before)
            ):
                raise MaterialUnavailable("material inbox replaced")
            # Both modes require the DB to exist. Do not use immutable=1: live WAL
            # commits must be visible even when a delivery worker holds a connection.
            mode = "ro" if readonly else "rw"
            with closing(
                sqlite3.connect(
                    self._path.as_uri() + "?mode=" + mode, uri=True, timeout=1 if readonly else 10
                )
            ) as db:
                after = self._path.lstat()
                _secure_file(after)
                if not os.path.samestat(before, after):
                    raise MaterialUnavailable("material inbox changed while opening")
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA query_only=ON" if readonly else "PRAGMA synchronous=FULL")
                if (self._binding is not None or pins is not None) and not initialize:
                    self._verify_existing(db)
                elif (
                    self._binding is None
                    and db.execute(
                        "SELECT 1 FROM sqlite_schema WHERE name='material_binding_v1'"
                    ).fetchone()
                    is not None
                ):
                    raise MaterialUnavailable("material inbox requires a binding")
                yield db
        except (OSError, sqlite3.Error):
            raise MaterialUnavailable("material inbox unavailable") from None

    @classmethod
    def list_metadata(
        cls, root: Path, *, sources: set[str], kinds: set[str], before: int | None
    ) -> dict:
        """Project only receipts in an existing unbound inbox, never opening a payload."""
        if before is not None and (type(before) is not int or not 1 <= before < 2**63):
            raise ValueError("invalid material cursor")
        # The ordinary constructor creates/seeds tables and so is not a read path.
        inbox = cls.__new__(cls)
        inbox.root, inbox._binding = root, None
        return inbox.receipt_metadata(sources=sources, kinds=kinds, before=before)

    def receipt_metadata(self, *, sources: set[str], kinds: set[str], before: int | None) -> dict:
        """Read a metadata-only page using this already bound inbox's own pins."""
        if before is not None and (type(before) is not int or not 1 <= before < 2**63):
            raise ValueError("invalid material cursor")
        upper = 2**63 - 1 if before is None else before - 1
        with self._connect(readonly=True) as db:
            rows = db.execute(
                "SELECT seq,id,kind,metadata,size,state FROM materials_v1 "
                "WHERE seq <= ? AND source IN (SELECT value FROM json_each(?)) "
                "AND kind IN (SELECT value FROM json_each(?)) ORDER BY seq DESC LIMIT 26",
                (upper, json.dumps(sorted(sources)), json.dumps(sorted(kinds))),
            ).fetchall()
        items = []
        try:
            for row in rows[:25]:
                material = Material.model_validate_json(row["metadata"])
                if (
                    row["seq"] < 1
                    or row["kind"] != material.kind
                    or not isinstance(row["id"], str)
                    or str(UUID(row["id"])) != row["id"]
                    or type(row["size"]) is not int
                    or not 1 <= row["size"] <= MAX_MATERIAL_BYTES
                    or row["state"] not in ("accepted", "dispatched", "rejected")
                ):
                    raise ValueError
                items.append(
                    dict(
                        id=row["id"],
                        kind=material.kind,
                        media_type=material.media_type,
                        captured_at=material.captured_at,
                        ended_at=material.ended_at,
                        size=row["size"],
                        state=row["state"],
                    )
                )
        except (TypeError, ValueError):
            raise MaterialUnavailable("invalid receipt metadata") from None
        return {"items": items, "next_before": rows[24]["seq"] if len(rows) > 25 else None}

    @staticmethod
    def _original_item(row: sqlite3.Row) -> dict:
        try:
            material = Material.model_validate_json(row["metadata"])
            if (
                row["seq"] < 1
                or not isinstance(row["id"], str)
                or str(UUID(row["id"])) != row["id"]
                or not re.fullmatch(IDENTIFIER, row["source"])
                or material.kind != row["kind"]
                or material.material_id != row["material_id"]
                or material.captured_at != row["captured_at"]
                or type(row["size"]) is not int
                or not 1 <= row["size"] <= MAX_MATERIAL_BYTES
                or (
                    row["payload_type"] != "null"
                    and (row["payload_type"] != "blob" or row["payload_size"] != row["size"])
                )
            ):
                raise ValueError
        except (TypeError, ValueError):
            raise MaterialUnavailable("invalid original metadata") from None
        return dict(
            id=row["id"],
            source=row["source"],
            kind=material.kind,
            version=material.version,
            media_type=material.media_type,
            captured_at=material.captured_at,
            ended_at=material.ended_at,
            size=row["size"],
            state=row["state"],
        )

    def originals(
        self,
        request: OriginalRequest,
        *,
        sources: set[str] | None,
        finished: Callable[[str, str], bool] | None = None,
    ) -> dict:
        """Operate on one account's retained materials. None requires a prevalidated transaction."""
        if sources is not None and request.source is not None and request.source not in sources:
            raise MaterialRejected("unknown material source")
        params = {
            "sources": json.dumps(sorted(sources)) if sources is not None else None,
            "source": request.source,
            "since": request.since,
            "until": request.until,
            "kind": request.kind,
            "kinds": json.dumps(self._original_scope.kinds),
            "prefix": json.dumps(self._original_scope.prefix),
            "id": request.before if request.op == "list" else request.id,
        }
        # Only metadata and BLOB lengths enter the projection, never the entire payload.
        query = (
            "SELECT seq,id,source,kind,metadata,material_id,size,state,target,"
            "typeof(payload) AS payload_type,"
            "length(payload) AS payload_size,json_extract(metadata,'$.captured_at') AS captured_at "
            "FROM materials_v1 WHERE kind IN (SELECT value FROM json_each(:kinds)) "
            "AND EXISTS (SELECT 1 FROM json_each(:prefix) WHERE instr(source,value)=1) "
            "AND (:kind IS NULL OR kind=:kind) "
            "AND state IN ('accepted','dispatched') "
            "AND (:sources IS NULL OR source IN (SELECT value FROM json_each(:sources))) "
            "AND (:source IS NULL OR source=:source) "
            "AND (:since IS NULL OR rtrim(captured_at,'Z') >= rtrim(:since,'Z')) "
            "AND (:until IS NULL OR rtrim(captured_at,'Z') < rtrim(:until,'Z')) "
        )
        write = request.op == "delete"
        with self._connect(readonly=not write) as db, db:
            if sources is None and not (self._sources_verified and db.in_transaction):
                raise MaterialRejected("missing material source authorization")
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            row = None
            if params["id"] is not None:
                # A deleted receipt is still an authorized pagination anchor and delete retry.
                row = db.execute(query + "AND id=:id", params).fetchone()
                if row is None:
                    raise MaterialRejected("original not found")
                item = self._original_item(row)
                if write:
                    if row["state"] == "accepted":
                        raise MaterialConflict("delivery outstanding")
                    if row["payload_type"] != "null":
                        # A retained reference is not an independent worker copy. Only
                        # its trusted owner may prove terminal state, never the caller.
                        if row["target"].startswith("@held:") and (
                            finished is None or finished(row["source"], row["id"]) is not True
                        ):
                            raise MaterialConflict("original still in use")
                        db.execute(
                            "UPDATE materials_v1 SET payload=NULL WHERE seq=?", (row["seq"],)
                        )
                    return {}
                if request.op != "list":
                    if row["payload_type"] == "null":
                        raise MaterialRejected("original not found")
                    if request.op == "detail":
                        return item
                    if request.op != "chunk" or request.offset + request.length > row["size"]:
                        raise MaterialRejected("invalid original range")
                    with db.blobopen("materials_v1", "payload", row["seq"], readonly=True) as blob:
                        blob.seek(request.offset)
                        data = blob.read(request.length)
                        if len(data) != request.length:
                            raise MaterialUnavailable("short original read")
                    return {"data": base64.b64encode(data).decode("ascii")}

            # Canonical UTC has either zero or six fractional digits. Strip the final Z
            # so an exact second sorts before its fractions, without losing microseconds.
            rows = db.execute(
                query + "AND payload IS NOT NULL "
                "AND (:id IS NULL OR (rtrim(captured_at,'Z'),id) < (:stamp,:id)) "
                "ORDER BY rtrim(captured_at,'Z') DESC,id DESC LIMIT :count",
                params
                | {"stamp": row["captured_at"][:-1] if row else None, "count": request.limit + 1},
            ).fetchall()
            items = [self._original_item(r) for r in rows[: request.limit]]
            return {
                "items": items,
                "next_before": items[-1]["id"] if len(rows) > request.limit else None,
            }

    @staticmethod
    def _existing(db: sqlite3.Connection, source: str, material: Material) -> sqlite3.Row | None:
        return db.execute(
            "SELECT id,metadata,size,limit_bytes,digest,state,payload IS NOT NULL AS retained "
            "FROM materials_v1 "
            "WHERE source=? AND kind=? AND material_id=?",
            (source, material.kind, material.material_id),
        ).fetchone()

    def limit(self, source: str, material: Material, policy: Policy) -> int:
        if re.fullmatch(IDENTIFIER, source) is None:
            raise MaterialRejected("invalid source")
        with self._connect() as db:
            row = self._existing(db, source, material)
        if row is not None:
            if row["metadata"] != material.model_dump_json():
                raise MaterialConflict("material identity conflict")
            # The caller still authenticates this source. Replay ignores new routes.
            return row["limit_bytes"]
        return policy.limit(source, material.kind, material.version)

    @staticmethod
    def _matching_receipt(
        row: sqlite3.Row, metadata: str, size: int, sha256: str, *, archive: bool
    ) -> Receipt:
        if (row["metadata"], row["size"], row["digest"]) != (metadata, size, sha256) or (
            archive and (row["state"] != "dispatched" or not row["retained"])
        ):
            raise MaterialConflict("material identity conflict")
        return Receipt(row["id"], row["state"], True)

    def receipt(
        self, source: str, material: Material, *, size: int, sha256: str, archive: bool = False
    ) -> Receipt | None:
        """Look up an authenticated replay without accepting or re-uploading its bytes."""
        if re.fullmatch(IDENTIFIER, source) is None:
            raise MaterialRejected("invalid source")
        with self._connect() as db:
            row = self._existing(db, source, material)
        if row is None:
            return None
        return self._matching_receipt(
            row, material.model_dump_json(), size, sha256, archive=archive
        )

    def accept(self, source: str, material: Material, stream: BinaryIO, policy: Policy) -> Receipt:
        return self._accept(source, material, stream, policy)

    def accept_verified(
        self,
        source: str,
        material: Material,
        stream: BinaryIO,
        policy: Policy,
        *,
        size: int,
        sha256: str,
    ) -> Receipt:
        """Compare the transport manifest to the same bytes that are durably saved."""
        return self._accept(source, material, stream, policy, expected=(size, sha256))

    def store_original(
        self,
        source: str,
        material: Material,
        stream: BinaryIO,
        *,
        size: int,
        sha256: str,
        max_bytes: int,
    ) -> Receipt:
        """Trusted archive-only intake. No consumer, worker claim or synthetic job.

        The admitted transport supplies its own size cap, never one from a client.
        As for Context, dispatched means a durable handoff to the archive itself.
        """
        scope = self._original_scope
        if not source.startswith(scope.prefix) or material.kind not in scope.kinds:
            raise MaterialRejected("original outside configured scope")
        route = Route(
            source=source,
            kind=material.kind,
            versions=(material.version,),
            target="originals",
            max_bytes=max_bytes,
        )
        return self._accept(
            source,
            material,
            stream,
            Policy([route]),
            expected=(size, sha256),
            destination="original",
        )

    def archive_context(
        self,
        source: str,
        material: Material,
        stream: BinaryIO,
        policy: Policy,
        *,
        size: int,
        sha256: str,
    ) -> Receipt:
        """Commit the original Context to its terminal archive in the account inbox.

        Unlike queue delivery, completion here must not discard the durable blob.
        """
        if (
            (material.kind, material.version, material.media_type)
            != ("recording_context", 1, "application/gzip")
            or type(size) is not int
            or not 1 <= size <= MAX_CONTEXT_BYTES
        ):
            raise MaterialRejected("invalid recording context format or size")
        return self._accept(
            source, material, stream, policy, expected=(size, sha256), destination="context"
        )

    def _accept(
        self,
        source: str,
        material: Material,
        stream: BinaryIO,
        policy: Policy,
        *,
        expected: tuple[int, str] | None = None,
        destination: Literal["queue", "context", "original"] = "queue",
    ) -> Receipt:
        limit = self.limit(source, material, policy)
        if expected is not None:
            if (
                type(expected[0]) is not int
                or not 1 <= expected[0] <= MAX_MATERIAL_BYTES
                or not isinstance(expected[1], str)
                or not re.fullmatch(r"[0-9a-f]{64}", expected[1])
            ):
                raise MaterialRejected("invalid material attachment")
            limit = min(limit, expected[0])
        try:
            with tempfile.TemporaryFile(dir=self.root) as staged:
                digest = hashlib.sha256()
                size = 0
                while True:
                    want = min(_CHUNK, limit + 1 - size)
                    block = stream.read(want)
                    if not isinstance(block, bytes) or len(block) > want:
                        raise MaterialRejected("invalid material stream")
                    if not block:
                        break
                    size += len(block)
                    if size > limit:
                        raise MaterialRejected("material exceeds size limit")
                    digest.update(block)
                    staged.write(block)
                if not size:
                    raise MaterialRejected("empty material")
                fingerprint = digest.hexdigest()
                if expected is not None and (size, fingerprint) != expected:
                    raise MaterialRejected("material attachment mismatch")
                staged.seek(0)
                if destination == "context":
                    validate_context(staged)
                    staged.seek(0)
                return self._save(
                    source,
                    material,
                    staged,
                    policy,
                    size,
                    fingerprint,
                    destination=destination,
                )
        except OSError:
            raise MaterialUnavailable("cannot stage material") from None

    def _save(
        self,
        source: str,
        material: Material,
        staged: BinaryIO,
        policy: Policy,
        size: int,
        digest: str,
        *,
        destination: Literal["queue", "context", "original"] = "queue",
    ) -> Receipt:
        meta = material.model_dump_json()
        state = "accepted" if destination == "queue" else "dispatched"
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._existing(db, source, material)
            if row is not None:
                return self._matching_receipt(
                    row, meta, size, digest, archive=destination == "context"
                )
            route = policy.route(source, material.kind, material.version)
            if size > route.max_bytes:
                raise MaterialRejected("material exceeds size limit")
            identifier = str(uuid4())
            seq = db.execute(
                "INSERT INTO materials_v1 (id,source,kind,material_id,metadata,target,"
                "size,limit_bytes,digest,"
                "state,payload) VALUES (?,?,?,?,?,?,?,?,?,?,zeroblob(?))",
                (
                    identifier,
                    source,
                    material.kind,
                    material.material_id,
                    meta,
                    route.target,
                    size,
                    route.max_bytes,
                    digest,
                    state,
                    size,
                ),
            ).lastrowid
            assert seq is not None
            with db.blobopen("materials_v1", "payload", seq) as blob:
                while block := staged.read(_CHUNK):
                    blob.write(block)
            return Receipt(identifier, state, False)

    @contextmanager
    def _worker_lock(self, target: str) -> Iterator[bool]:
        if re.fullmatch(KIND, target) is None:
            raise ValueError("invalid material target")
        self._check_root()
        try:
            fd = os.open(
                self.root / f"worker-{target}.lock",
                os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR,
                0o600,
            )
        except OSError:
            raise MaterialUnavailable("cannot open material worker lock") from None
        try:
            _secure_file(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    def high_watermark(self) -> int:
        """Last committed receipt, including terminal ones. Never consult capture clocks."""
        with self._connect(readonly=True) as db:
            return db.execute("SELECT coalesce(max(seq),0) FROM materials_v1").fetchone()[0]

    def archived_context(
        self, *, after: int, through: int, prefix: str
    ) -> tuple[int, bytes] | None:
        """Trusted local reader under account admission. Only content-addressed archives."""
        if not getattr(self, "_sources_verified", False) or not prefix:
            raise MaterialRejected("verified account inbox required")
        with self._connect(readonly=True) as db:
            row = db.execute(
                "SELECT seq,size,digest,length(payload) AS stored FROM materials_v1 "
                "WHERE kind='recording_context' AND target='recording_context_archive' "
                "AND state='dispatched' AND material_id=? || digest AND seq>? AND seq<=? "
                "ORDER BY seq LIMIT 1",
                (prefix, after, through),
            ).fetchone()
            if row is None:
                return None
            if not 0 < row["size"] <= MAX_CONTEXT_BYTES or row["stored"] != row["size"]:
                raise MaterialUnavailable("archive size mismatch")
            with db.blobopen("materials_v1", "payload", row["seq"], readonly=True) as blob:
                data = blob.read()
            if hashlib.sha256(data).hexdigest() != row["digest"]:
                raise MaterialUnavailable("archive integrity check failed")
            return row["seq"], data

    @staticmethod
    def _head(
        db: sqlite3.Connection, target: str, *, after: int = 0, kind: str | None = None
    ) -> sqlite3.Row | None:
        return db.execute(
            "SELECT seq,id,source,metadata,digest,size,c.receipt_id IS NOT NULL AS claimed "
            "FROM materials_v1 LEFT JOIN material_remote_claims_v1 c ON c.receipt_id=id "
            "WHERE target=? AND state='accepted' AND seq>? AND (? IS NULL OR kind=?) "
            "ORDER BY seq LIMIT 1",
            (target, after, kind, kind),
        ).fetchone()

    @staticmethod
    def _delivery(row: sqlite3.Row, target: str) -> Delivery:
        return Delivery(
            row["id"], row["source"], target, Material.model_validate_json(row["metadata"])
        )

    def copy_reference(
        self, target: str, source: str, receipt_id: str, sha256: str, size: int, output: BinaryIO
    ) -> None:
        """Trusted local consumer only. Never hold a read transaction during inference."""
        with self._connect(readonly=True) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            row = db.execute(
                "SELECT seq FROM materials_v1 WHERE target=? AND source=? AND id=? "
                "AND state='dispatched' AND digest=? AND size=? AND length(payload)=size",
                ("@held:" + target, source, receipt_id, sha256, size),
            ).fetchone()
            if row is None:
                raise MaterialUnavailable("missing material reference")
            digest = hashlib.sha256()
            with db.blobopen("materials_v1", "payload", row[0], readonly=True) as blob:
                while block := blob.read(_CHUNK):
                    digest.update(block)
                    if output.write(block) != len(block):
                        raise MaterialUnavailable("short material write")
            if digest.hexdigest() != sha256:
                raise MaterialUnavailable("material reference integrity check failed")

    def deliver_once(
        self,
        target: str,
        handle: Callable[[Delivery, BinaryIO], Literal["hold"] | None],
        *,
        after: int = 0,
        kind: str | None = None,
        variants: tuple[str, ...] = (),
    ) -> Literal["idle", "busy", "dispatched", "rejected"]:
        """Select before opening the payload. Skipped receipts remain untouched."""
        if type(after) is not int or not 0 <= after < 2**63:
            raise ValueError("invalid material cutoff")
        if kind is not None and (not isinstance(kind, str) or not re.fullmatch(KIND, kind)):
            raise ValueError("invalid material kind")
        # Local variants carry an immutable processing selection. Share the
        # primary lease and respect FIFO even when a later policy differs.
        targets = sorted({target, *variants})
        with ExitStack() as leases:
            if not all(leases.enter_context(self._worker_lock(t)) for t in targets):
                return "busy"
            with self._connect() as db:
                heads = [
                    (row, t)
                    for t in targets
                    if (row := self._head(db, t, after=after, kind=kind)) is not None
                ]
                if not heads:
                    return "idle"
                row, selected = min(heads, key=lambda pair: pair[0]["seq"])
                if row["claimed"]:
                    return "busy"
                delivery = self._delivery(row, selected)
                hold = False
                state: Literal["dispatched", "rejected"] = "dispatched"
                with db.blobopen("materials_v1", "payload", row["seq"], readonly=True) as blob:
                    digest = hashlib.sha256()
                    while chunk := blob.read(_CHUNK):
                        digest.update(chunk)
                    if len(blob) != row["size"] or digest.hexdigest() != row["digest"]:
                        raise MaterialUnavailable("stored material integrity check failed")
                    blob.seek(0)
                    try:
                        hold = handle(delivery, cast(BinaryIO, blob)) == "hold"
                    except InvalidPayload:
                        state = "rejected"
                with db:
                    self._finish(db, delivery.id, state)
                    # @ cannot occur in a routed KIND. Mark the terminal destination
                    # atomically with handoff; old readers need no schema migration.
                    if (
                        hold
                        and db.execute(
                            "UPDATE materials_v1 SET target=? WHERE id=? AND payload IS NOT NULL",
                            ("@held:" + target, delivery.id),
                        ).rowcount
                        != 1
                    ):
                        raise MaterialUnavailable("reference requires retained original")
                return state

    def _consume_ticket(self, operation: str | None, expires: int | None) -> None:
        """Burn an authenticated operation before looking at queue state, including idle.

        Persist clock advancement/expiry cleanup even when the candidate is rejected.
        Otherwise a later clock rollback could resurrect the very ticket we discarded.
        """
        if not isinstance(operation, str) or not re.fullmatch(r"[a-f0-9]{32}", operation):
            raise MaterialRejected("invalid material claim ticket")
        if type(expires) is not int:
            raise MaterialRejected("invalid material claim ticket")
        digest = hashlib.sha256(operation.encode("ascii")).digest()
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            floor = db.execute(
                "SELECT observed FROM material_tick_clock_v1 WHERE singleton=1"
            ).fetchone()
            if floor is None or now < floor[0]:
                raise MaterialUnavailable("material claim clock unavailable")
            db.execute("UPDATE material_tick_clock_v1 SET observed=? WHERE singleton=1", (now,))
            db.execute("DELETE FROM material_tick_nonces_v1 WHERE expires<=?", (now,))
            full = False
            if now < expires <= now + 60:
                full = (
                    db.execute("SELECT count(*) FROM material_tick_nonces_v1").fetchone()[0]
                    >= _MAX_TICKETS
                )
                if (
                    not full
                    and db.execute(
                        "INSERT OR IGNORE INTO material_tick_nonces_v1 VALUES (?,?)",
                        (digest, expires),
                    ).rowcount
                    == 1
                ):
                    return
        if full:
            raise MaterialUnavailable("material claim ticket store full")
        raise MaterialRejected("invalid or used material claim ticket")

    def claim_remote(
        self,
        target: str,
        *,
        max_bytes: int,
        operation: str | None = None,
        expires: int | None = None,
        check_delivery: Callable[[Delivery], None] | None = None,
    ) -> tuple[Delivery, bytes, str] | None:
        """Persist a one-shot claim before releasing any bytes to the trusted transport.

        A lost response pins this target's head indefinitely; neither pump replays it.
        """
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_MATERIAL_BYTES:
            raise ValueError("invalid remote material limit")
        if operation is not None or expires is not None:
            self._consume_ticket(operation, expires)
        with self._worker_lock(target) as locked:
            if not locked:
                raise MaterialUnavailable("material target busy")
            with self._connect() as db:
                row = self._head(db, target)
                if row is None:
                    return None
                if row["claimed"]:
                    raise MaterialUnavailable("material claim outstanding")
                delivery = self._delivery(row, target)
                # Trusted, local, read-only check: rejecting the head must not open the
                # body, pin a one-shot claim, dequeue it or bypass FIFO. Ticket is spent.
                if check_delivery is not None:
                    check_delivery(delivery)
                with db.blobopen("materials_v1", "payload", row["seq"], readonly=True) as blob:
                    if not 0 < len(blob) == row["size"] <= max_bytes:
                        raise MaterialUnavailable("remote material size not admissible")
                    payload = blob.read(row["size"])
                    if hashlib.sha256(payload).hexdigest() != row["digest"]:
                        raise MaterialUnavailable("stored material integrity check failed")
                token = secrets.token_urlsafe(32)
                with db:
                    db.execute(
                        "INSERT INTO material_remote_claims_v1(receipt_id,token_digest) "
                        "VALUES (?,?)",
                        (delivery.id, hashlib.sha256(token.encode("ascii")).digest()),
                    )
                return delivery, payload, token

    def complete_remote(self, target: str, receipt_id: str, claim_token: str) -> None:
        """Acknowledge exactly this remote claim; retries of that acknowledgment are safe."""
        if re.fullmatch(KIND, target) is None:
            raise ValueError("invalid material target")
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", claim_token) is None:
            raise MaterialRejected("invalid material claim")
        digest = hashlib.sha256(claim_token.encode("ascii")).digest()
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,c.token_digest FROM materials_v1 "
                "JOIN material_remote_claims_v1 c ON c.receipt_id=id WHERE id=? AND target=?",
                (receipt_id, target),
            ).fetchone()
            if row is None or not secrets.compare_digest(digest, row["token_digest"]):
                raise MaterialRejected("invalid material claim")
            if row["state"] == "dispatched":
                return
            if row["state"] != "accepted":
                raise MaterialUnavailable("inconsistent material claim state")
            self._finish(db, receipt_id, "dispatched")

    def _finish(self, db: sqlite3.Connection, receipt_id: str, state: str) -> None:
        if (
            state == "dispatched"
            and db.execute(
                "UPDATE materials_v1 SET state='dispatched' WHERE id=? "
                "AND kind IN (SELECT value FROM json_each(?)) "
                "AND EXISTS (SELECT 1 FROM json_each(?) WHERE instr(source,value)=1)",
                (
                    receipt_id,
                    json.dumps(self._original_scope.kinds),
                    json.dumps(self._original_scope.prefix),
                ),
            ).rowcount
        ):
            return
        db.execute("UPDATE materials_v1 SET state=?,payload=NULL WHERE id=?", (state, receipt_id))
