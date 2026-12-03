"""Single-host, durable queue. Delivery is replayable, not exactly once."""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, cast
from uuid import uuid4

from ear_contracts.source_material import IDENTIFIER, KIND, Material

from ear_materials.policy import (
    InvalidPayload,
    MaterialConflict,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
)

_CHUNK = 256 << 10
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


def _secure_file(fd: int) -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
    ):
        raise MaterialUnavailable("unsafe materials file")


class Inbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._check_root()
        with self._connect() as db:
            try:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(_SCHEMA)
            except sqlite3.Error:
                raise MaterialUnavailable("material inbox unavailable") from None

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
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._check_root()
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600)
            try:
                _secure_file(fd)
            finally:
                os.close(fd)
            with closing(sqlite3.connect(self._path, timeout=10)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=FULL")
                yield db
        except (OSError, sqlite3.Error):
            raise MaterialUnavailable("material inbox unavailable") from None

    @staticmethod
    def _existing(db: sqlite3.Connection, source: str, material: Material) -> sqlite3.Row | None:
        return db.execute(
            "SELECT id,metadata,size,limit_bytes,digest,state FROM materials_v1 "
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

    def accept(self, source: str, material: Material, stream: BinaryIO, policy: Policy) -> Receipt:
        limit = self.limit(source, material, policy)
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
                staged.seek(0)
                return self._save(source, material, staged, policy, size, digest.hexdigest())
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
    ) -> Receipt:
        meta = material.model_dump_json()
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._existing(db, source, material)
            if row is not None:
                if (row["metadata"], row["size"], row["digest"]) != (meta, size, digest):
                    raise MaterialConflict("material identity conflict")
                return Receipt(row["id"], row["state"], True)
            route = policy.route(source, material.kind, material.version)
            if size > route.max_bytes:
                raise MaterialRejected("material exceeds size limit")
            identifier = str(uuid4())
            seq = db.execute(
                "INSERT INTO materials_v1 (id,source,kind,material_id,metadata,target,"
                "size,limit_bytes,digest,"
                "state,payload) VALUES (?,?,?,?,?,?,?,?,?,'accepted',zeroblob(?))",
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
                    size,
                ),
            ).lastrowid
            assert seq is not None
            with db.blobopen("materials_v1", "payload", seq) as blob:
                while block := staged.read(_CHUNK):
                    blob.write(block)
            return Receipt(identifier, "accepted", False)

    def deliver_once(
        self, target: str, handle: Callable[[Delivery, BinaryIO], None]
    ) -> Literal["idle", "busy", "dispatched", "rejected"]:
        """One job per target. Handler must acknowledge idempotent durable acceptance."""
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
            _secure_file(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            with self._connect() as db:
                row = db.execute(
                    "SELECT seq,id,source,metadata,digest,size FROM materials_v1 "
                    "WHERE target=? AND state='accepted' ORDER BY seq LIMIT 1",
                    (target,),
                ).fetchone()
                if row is None:
                    return "idle"
                delivery = Delivery(
                    row["id"], row["source"], target, Material.model_validate_json(row["metadata"])
                )
                state: Literal["dispatched", "rejected"] = "dispatched"
                with db.blobopen("materials_v1", "payload", row["seq"], readonly=True) as blob:
                    digest = hashlib.sha256()
                    while chunk := blob.read(_CHUNK):
                        digest.update(chunk)
                    if len(blob) != row["size"] or digest.hexdigest() != row["digest"]:
                        raise MaterialUnavailable("stored material integrity check failed")
                    blob.seek(0)
                    try:
                        handle(delivery, cast(BinaryIO, blob))
                    except InvalidPayload:
                        state = "rejected"
                with db:
                    db.execute(
                        "UPDATE materials_v1 SET state=?, payload=NULL WHERE seq=?",
                        (state, row["seq"]),
                    )
                return state
        finally:
            os.close(fd)
