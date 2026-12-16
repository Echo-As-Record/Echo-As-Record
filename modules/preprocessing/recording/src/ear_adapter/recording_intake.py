"""Private, durable native recording intake; no network, discovery, or legacy service."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, Literal, NoReturn

from ear_contracts import is_id, new_id
from ear_recording_contracts.native_audio import RecordingPhase

from ear_adapter.native_channels import MAX_AUDIO_BYTES, ChannelInputError, _parent
from ear_adapter.task_placement import PHASES, processor_phases

ReferenceReader = Callable[[str, str, str, int, BinaryIO], None]
_reader: ContextVar[ReferenceReader | None] = ContextVar("recording_reference", default=None)


@contextmanager
def reference_reader(reader: ReferenceReader | None) -> Iterator[None]:
    """Bind the host's narrow account capability only for this worker pass."""
    token = _reader.set(reader)
    try:
        yield
    finally:
        _reader.reset(token)


MAX_CONTEXT_BYTES = 16 << 20
# Only for comparing an assertion to decoded media, not for comparing two assertions.
MEDIA_END_TOLERANCE = timedelta(milliseconds=1)


def media_end_tolerance(channel: str, media: str) -> timedelta:
    # Temporary allowance for device capture clocks vs. encoded MP4 duration.
    # Never adjust decoded samples or use this to reconcile two declarations.
    if channel.startswith(("phone:", "desktop:")) and media == "audio/mp4":
        return timedelta(milliseconds=200)
    return MEDIA_END_TOLERANCE


DECODED_END_KEY = "decoded_ended_at"
PUBLISHED_AUDIO_REF_KEY = "audio_ref_id"
SPLIT_SETTINGS_KEY = "split_processor_settings"
_MAX_CONTEXT_LINE = 256 << 10
_MAX_RESULT_BYTES = 16 << 20
_BLOCK = 128 << 10
_MAX_ATTEMPTS = 3
_RETRYABLE_PROCESSOR_ERRORS = (
    "processing_failed",
    "retry_exhausted",
    "audio_decode_failed",
    "audio_duration_mismatch",
)
_DB = "intake.sqlite3"
_LOCK = "worker.lock"
_READY = "worker.ready"
_READY_NEXT = ".worker.ready.next"
_BLOBS = "blobs"
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_AUDIO = {"audio/wav": ".wav", "audio/mp4": ".m4a"}
_COMPONENT = re.compile(r"[A-Za-z0-9._-]{1,128}")
_SOURCE_ID = re.compile(r"[A-Za-z0-9._:-]{1,512}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class IntakeConflict(ValueError):
    """Content, source binding, or capture timing conflicts with an accepted recording."""


class IntakeInvalid(ValueError):
    """Invalid metadata or stream; diagnostics never include input values."""


class IntakeStorageError(RuntimeError):
    """Unsafe or unavailable local storage. No durable acceptance is claimed."""


class WorkerBusy(RuntimeError):
    """Another process already holds the spool's worker lock."""


class CutoverRequired(RuntimeError):
    """A trusted operator has not armed this spool for new audio uploads."""


@dataclass(frozen=True, slots=True)
class Receipt:
    id: str
    duplicate: bool
    state: str


def _component(value: str) -> bool:
    return (
        isinstance(value, str)
        and _COMPONENT.fullmatch(value) is not None
        and value
        not in {
            ".",
            "..",
        }
    )


def phone_source_id(device: str, group: str, segment_index: int, kind: str) -> str:
    """Stable identity for validated iOS/Octopus phone fields, independent of record ID/path."""
    if (
        not _component(device)
        or not _component(group)
        or type(segment_index) is not int
        or not 0 <= segment_index <= 2**31 - 1
        or kind not in ("audio", "context")
    ):
        raise IntakeInvalid("invalid phone identity")
    key = f"{device.lower()}:{group}:{segment_index}:{kind}"
    return "phone-v1:" + hashlib.sha256(key.encode("ascii")).hexdigest()


def _utc(value: str) -> str:
    if isinstance(value, str) and _TIMESTAMP.fullmatch(value) is not None:
        try:
            return (
                datetime.fromisoformat(value.upper())
                .astimezone(UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (OverflowError, ValueError):
            pass
    raise IntakeInvalid("invalid recording time")


def _end(value: str | None, start: str) -> str | None:
    if value is None:
        return None
    end = _utc(value)
    if datetime.fromisoformat(end) <= datetime.fromisoformat(start):
        raise IntakeInvalid("invalid recording interval")
    return end


def _media(media_type: str, kind: str) -> tuple[str, str, int]:
    if not isinstance(media_type, str):
        raise IntakeInvalid("unsupported recording media")
    if kind == "audio":
        media = "audio/wav" if media_type == "audio/x-wav" else media_type
        if media in _AUDIO:
            return media, _AUDIO[media], MAX_AUDIO_BYTES
    if kind == "context" and media_type in ("application/gzip", "application/x-gzip"):
        return "application/gzip", ".jsonl.gz", MAX_CONTEXT_BYTES
    raise IntakeInvalid("unsupported recording media")


def _reject_constant(_: str) -> NoReturn:
    raise ValueError


def _validate_payload(file: BinaryIO, media: str, size: int) -> None:
    file.seek(0)
    if media == "application/gzip":
        # Check complete gzip/JSONL framing, not the meaning of the archived samples.
        # Bound both the inflated total and each JSON line, independent of the input cap.
        remaining = MAX_CONTEXT_BYTES
        try:
            with gzip.GzipFile(fileobj=file) as uncompressed:
                while line := uncompressed.readline(min(remaining, _MAX_CONTEXT_LINE) + 1):
                    remaining -= len(line)
                    if (
                        remaining < 0
                        or len(line) > _MAX_CONTEXT_LINE
                        or not line.endswith(b"\n")
                        or not isinstance(
                            json.loads(line.decode("utf-8"), parse_constant=_reject_constant), dict
                        )
                    ):
                        raise ValueError
            if remaining == MAX_CONTEXT_BYTES:
                raise ValueError
        except (ValueError, EOFError, gzip.BadGzipFile, zlib.error, RecursionError):
            raise IntakeInvalid("invalid phone context") from None
        return
    header = file.read(12)
    if media == "audio/wav":
        valid = len(header) == 12 and header[:4] in (b"RIFF", b"RF64") and header[8:12] == b"WAVE"
    else:
        # Recorders normally emit ftyp first. Permit bounded leading padding boxes.
        offset = 0
        valid = False
        while len(header) == 12:
            length = int.from_bytes(header[:4], "big")
            atom = header[4:8]
            if length < 8 or offset + length > size:
                break
            if atom == b"ftyp":
                valid = length >= 16 and size > offset + length
                break
            if atom not in (b"free", b"skip", b"wide") or offset + length > _BLOCK:
                break
            offset += length
            file.seek(offset)
            header = file.read(12)
    if not valid:
        raise IntakeInvalid("invalid audio container header")


def _copy(stream: BinaryIO, dest: BinaryIO | None, limit: int) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while True:
        want = min(_BLOCK, limit - size + 1)
        try:
            chunk = stream.read(want)
        except Exception:
            raise IntakeInvalid("recording stream read failed") from None
        if not isinstance(chunk, bytes) or len(chunk) > want:
            raise IntakeInvalid("invalid recording stream")
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise IntakeInvalid("recording exceeds size limit")
        if dest is not None:
            dest.write(chunk)
        digest.update(chunk)
    if not size:
        raise IntakeInvalid("empty recording")
    return digest.hexdigest(), size


def _private_directory(fd: int) -> None:
    if (info := os.fstat(fd)).st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise IntakeStorageError("recording spool directories must be owner-only (0700)")


def _regular(info: os.stat_result, mode: int) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != mode
    ):
        raise IntakeStorageError("unsafe recording spool file")


def _check_file(parent: int, name: str, mode: int) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    _regular(info, mode)
    return info


def _create_file(parent: int, name: str) -> int:
    return os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)


def _open_file(parent: int, name: str, mode: int, flags: int = _READ) -> int:
    before = _check_file(parent, name, mode)
    fd = os.open(name, flags, dir_fd=parent)
    try:
        after = os.fstat(fd)
        _regular(after, mode)
        if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
            raise IntakeStorageError("recording spool file changed")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _blob_name(digest: str, media: str) -> str:
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise IntakeStorageError("invalid stored recording digest")
    return digest + _AUDIO.get(media, ".jsonl.gz")


@contextmanager
def _verified_blob(parent: int, name: str, digest: str, size: int) -> Iterator[BinaryIO]:
    fd = _open_file(parent, name, 0o400)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if before.st_size != size or hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise IntakeStorageError("recording spool content mismatch")

        def fingerprint(info: os.stat_result) -> tuple[int, ...]:
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        expected = fingerprint(before)
        if expected != fingerprint(os.fstat(fd)):
            raise IntakeStorageError("recording spool file changed")
        stream.seek(0)
        yield stream
        linked = _check_file(parent, name, 0o400)
        if expected != fingerprint(os.fstat(fd)) or expected != fingerprint(linked):
            raise IntakeStorageError("recording spool file changed")


@contextmanager
def _safe_io() -> Iterator[None]:
    try:
        yield
    except (OSError, ChannelInputError, sqlite3.Error):
        raise IntakeStorageError("recording spool unavailable or unsafe") from None


class RecordingIntake:
    """One configured private directory on a trusted local POSIX volume.

    Create only the final directory; its existing ancestry must not contain
    symlinks. All publishers/workers must share this spool and its SQLite DB.
    Any HTTP authentication, source path validation, and rate limits are outside it.
    """

    def __init__(
        self, root: Path, *, context_max_bytes: int = MAX_CONTEXT_BYTES, create: bool = True
    ) -> None:
        # EarLink permits 32 MiB on the wire; retain the independent inflate bound.
        if type(context_max_bytes) is not int or not 0 < context_max_bytes <= 32 << 20:
            raise ValueError("invalid compressed Context limit")
        self.context_max_bytes = context_max_bytes
        self.root = root.absolute()
        if not self.root.name or ".." in self.root.parts:
            raise IntakeStorageError("invalid recording spool location")
        if not create:
            with self._directories(), self._db() as db:
                if db.execute("PRAGMA user_version").fetchone()[0] not in (2, 3):
                    raise IntakeStorageError("uninitialized recording spool")
            return
        with _safe_io(), _parent(self.root.parent, ()) as (parent, _):
            with suppress(FileExistsError):
                os.mkdir(self.root.name, 0o700, dir_fd=parent)
            os.fsync(parent)
        with self._directories(create=True) as (db_dir, blobs):
            # Refuse accidental cold reinitialization of a populated spool.
            try:
                _check_file(db_dir, _DB, 0o600)
            except FileNotFoundError:
                if os.listdir(blobs):
                    raise IntakeStorageError("recording spool database is missing") from None
                with suppress(FileExistsError):
                    os.close(_create_file(db_dir, _DB))
            with self._db(write=True) as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    if os.listdir(blobs):
                        raise IntakeStorageError("recording spool database is uninitialized")
                    self._create_jobs_v3(db, rebuild=False)
                    self._index_jobs_v3(db)
                    db.execute("""CREATE TABLE source_bindings (
                        collection_channel_id TEXT NOT NULL,
                        source TEXT NOT NULL, source_id TEXT NOT NULL,
                        job_id TEXT NOT NULL REFERENCES jobs(id),
                        PRIMARY KEY(collection_channel_id, source, source_id)
                    )""")
                    db.execute("PRAGMA user_version=3")
                elif version not in (2, 3):
                    raise IntakeStorageError("unsupported recording spool version")
            if version == 2:
                self._upgrade_v2_to_v3()
            os.fsync(db_dir)

    @staticmethod
    def _create_jobs_v3(db: sqlite3.Connection, *, rebuild: bool) -> None:
        table = "jobs_v3" if rebuild else "jobs"
        db.execute(f"""CREATE TABLE {table} (
            seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
            collection_channel_id TEXT NOT NULL,
            digest TEXT NOT NULL, size INTEGER NOT NULL,
            kind TEXT NOT NULL, media TEXT NOT NULL,
            started_at TEXT NOT NULL, ended_at TEXT,
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            ready_at REAL NOT NULL DEFAULT 0, error TEXT, result TEXT
        )""")

    @staticmethod
    def _index_jobs_v3(db: sqlite3.Connection) -> None:
        db.execute("CREATE INDEX ready_jobs ON jobs(state, seq) WHERE state='queued'")
        db.execute(
            "CREATE INDEX jobs_content_latest ON jobs(collection_channel_id, digest, seq DESC)"
        )
        db.execute(
            "CREATE UNIQUE INDEX jobs_one_nonfailed_content ON jobs(collection_channel_id, digest) "
            "WHERE state <> 'failed'"
        )

    def _upgrade_v2_to_v3(self) -> None:
        with self._directories() as (db_dir, _):
            with self._db() as db:
                if db.execute("PRAGMA user_version").fetchone()[0] == 3:
                    return
                db.execute("PRAGMA foreign_keys=OFF")
                db.execute("BEGIN IMMEDIATE")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 3:
                    return
                if version != 2:
                    raise IntakeStorageError("unsupported recording spool version")
                self._create_jobs_v3(db, rebuild=True)
                columns = (
                    "seq, id, collection_channel_id, digest, size, kind, media, started_at, "
                    "ended_at, state, attempts, ready_at, error, result"
                )
                db.execute(
                    f"INSERT INTO jobs_v3 ({columns}) SELECT {columns} FROM jobs ORDER BY seq"
                )
                db.execute("DROP TABLE jobs")
                db.execute("ALTER TABLE jobs_v3 RENAME TO jobs")
                self._index_jobs_v3(db)
                if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise IntakeStorageError("invalid recording spool foreign keys")
                db.execute("PRAGMA user_version=3")
            os.fsync(db_dir)

    @contextmanager
    def _directories(self, *, create: bool = False) -> Iterator[tuple[int, int]]:
        with _safe_io(), _parent(self.root, ()) as (root, _):
            _private_directory(root)
            try:
                blob_dir = os.open(_BLOBS, _READ | os.O_DIRECTORY, dir_fd=root)
            except FileNotFoundError:
                if not create:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(_BLOBS, 0o700, dir_fd=root)
                os.fsync(root)
                blob_dir = os.open(_BLOBS, _READ | os.O_DIRECTORY, dir_fd=root)
            try:
                _private_directory(blob_dir)
                yield root, blob_dir
            finally:
                os.close(blob_dir)

    @contextmanager
    def _db(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with _safe_io(), _parent(self.root, ()) as (root, _):
            _private_directory(root)
            _check_file(root, _DB, 0o600)
            with suppress(FileNotFoundError):
                _check_file(root, _DB + "-journal", 0o600)
            for suffix in ("-wal", "-shm"):
                with suppress(FileNotFoundError):
                    os.stat(_DB + suffix, dir_fd=root, follow_symlinks=False)
                    raise IntakeStorageError("unexpected recording spool journal mode")
            uri = (self.root / _DB).as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=15, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA synchronous=EXTRA")
                db.execute("PRAGMA foreign_keys=ON")
                if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                    raise IntakeStorageError("unexpected recording spool journal mode")
                if write:
                    db.execute("BEGIN IMMEDIATE")
                with db:
                    yield db

    @contextmanager
    def stage_upload(self) -> Iterator[BinaryIO]:
        """Anonymous request staging on the private spool volume, before acceptance."""
        with self._directories() as (root, _):
            stage = ".request-" + uuid.uuid4().hex
            fd = _create_file(root, stage)
            try:
                # Unlink before writing any bytes. This stage is never a blob or a job.
                os.unlink(stage, dir_fd=root)
                with open(fd, "w+b", buffering=0, closefd=False) as stream:
                    yield stream
            finally:
                os.close(fd)

    @contextmanager
    def _reference_stream(self) -> Iterator[tuple[BinaryIO, BinaryIO]]:
        with self._directories() as (root, _):
            name = ".reference-" + uuid.uuid4().hex
            with os.fdopen(_create_file(root, name), "w+b") as writer:
                try:
                    reader = _open_file(root, name, 0o600)
                finally:
                    os.unlink(name, dir_fd=root)
                with os.fdopen(reader, "rb") as audio:
                    if not os.path.samestat(os.fstat(writer.fileno()), os.fstat(reader)):
                        raise IntakeStorageError("reference stream changed")
                    yield writer, audio

    def accept(
        self,
        stream: BinaryIO,
        *,
        collection_channel_id: str,
        source: str,
        source_id: str | None,
        started_at: str,
        media_type: str,
        ended_at: str | None = None,
        kind: str = "audio",
        processor_settings: Mapping[str, object] | None = None,
        original_id: str | None = None,
    ) -> Receipt:
        """Copy from the current stream position. Return only after file and queue commit."""
        if not isinstance(collection_channel_id, str) or not _SOURCE_ID.fullmatch(
            collection_channel_id
        ):
            raise IntakeInvalid("invalid collection channel")
        if not _component(source) or (
            source_id is not None
            and (
                not isinstance(source_id, str)
                or _SOURCE_ID.fullmatch(source_id) is None
                or source_id in (".", "..")
            )
        ):
            raise IntakeInvalid("invalid recording source")
        start = _utc(started_at)
        end = _end(ended_at, start)
        media, suffix, limit = _media(media_type, kind)
        if kind == "context":
            limit = self.context_max_bytes
        phases = (
            processor_phases(processor_settings)
            if processor_settings is not None and kind == "audio"
            else None
        )
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (2, 3):
                raise IntakeStorageError("unsupported recording spool version")
            if source_id is not None:
                # Known identity metadata can be rejected before reading any bytes.
                # The final binding is still checked in the serialized write transaction.
                prior = db.execute(
                    "SELECT j.started_at, j.kind, j.media, j.ended_at FROM source_bindings s "
                    "JOIN jobs j ON s.job_id=j.id WHERE s.collection_channel_id=? "
                    "AND s.source=? AND s.source_id=?",
                    (collection_channel_id, source, source_id),
                ).fetchone()
                if prior is not None:
                    if (prior["started_at"], prior["kind"], prior["media"]) != (start, kind, media):
                        raise IntakeConflict("recording source metadata conflict")
                    if end is not None and prior["ended_at"] not in (None, end):
                        raise IntakeConflict("recording end conflict")
        if original_id is not None:
            if (
                kind != "audio"
                or source != "source_material"
                or source_id != f"source-material-v1:{original_id}"
                or str(uuid.UUID(original_id)) != original_id
                or not phases
            ):
                raise IntakeInvalid("invalid original reference")
            digest, size = _copy(stream, None, limit)
            _validate_payload(stream, media, size)
            if version == 2:
                self._upgrade_v2_to_v3()
            with self._db(write=True) as db:
                receipt = self._accept(
                    db,
                    None,
                    "",
                    digest,
                    suffix,
                    size,
                    collection_channel_id,
                    source,
                    source_id,
                    start,
                    end,
                    kind,
                    media,
                    original_id=original_id,
                    phases=phases,
                )
                if not receipt.duplicate:
                    self._freeze_processors(db, receipt.id, phases)
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS material_references ("
                        "job_id TEXT PRIMARY KEY REFERENCES jobs(id), "
                        "receipt_id TEXT NOT NULL UNIQUE)"
                    )
                    db.execute(
                        "INSERT INTO material_references VALUES (?,?)", (receipt.id, original_id)
                    )
            return receipt
        with self._directories() as (_, blobs):
            stage = ".upload-" + uuid.uuid4().hex
            fd = _create_file(blobs, stage)
            try:
                with os.fdopen(fd, "w+b") as file:
                    digest, size = _copy(stream, file, limit)
                    _validate_payload(file, media, size)
                    file.flush()
                    os.fchmod(file.fileno(), 0o400)
                    os.fsync(file.fileno())
                if version == 2:
                    self._upgrade_v2_to_v3()
                with self._db(write=True) as db:
                    receipt = self._accept(
                        db,
                        blobs,
                        stage,
                        digest,
                        suffix,
                        size,
                        collection_channel_id,
                        source,
                        source_id,
                        start,
                        end,
                        kind,
                        media,
                        phases=phases,
                    )
                    if phases is not None and not receipt.duplicate:
                        self._freeze_processors(db, receipt.id, phases)
                return receipt
            finally:
                # A crash can leave an unreferenced stage or blob, never a job without
                # a durable blob. No online deletion of content-addressed names.
                with suppress(FileNotFoundError):
                    os.unlink(stage, dir_fd=blobs)

    @staticmethod
    def _has_material_reference(db: sqlite3.Connection, job_id: str) -> bool:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_references'"
        ).fetchone():
            return False
        return (
            db.execute("SELECT 1 FROM material_references WHERE job_id=?", (job_id,)).fetchone()
            is not None
        )

    @classmethod
    def _accept(
        cls,
        db: sqlite3.Connection,
        blobs: int | None,
        stage: str,
        digest: str,
        suffix: str,
        size: int,
        collection_channel_id: str,
        source: str,
        source_id: str | None,
        start: str,
        end: str | None,
        kind: str,
        media: str,
        *,
        original_id: str | None = None,
        phases: tuple[RecordingPhase, ...] | None = None,
    ) -> Receipt:
        if db.execute("PRAGMA user_version").fetchone()[0] != 3:
            raise IntakeStorageError("unsupported recording spool version")
        bound = None
        if source_id is not None:
            bound = db.execute(
                "SELECT j.id, j.seq, j.digest, j.started_at, j.ended_at, j.kind, j.media, "
                "j.size, j.state FROM source_bindings s JOIN jobs j ON j.id=s.job_id "
                "WHERE s.collection_channel_id=? AND s.source=? AND s.source_id=?",
                (collection_channel_id, source, source_id),
            ).fetchone()
            if bound is not None and bound["digest"] != digest:
                raise IntakeConflict("recording source identity conflict")

        latest = db.execute(
            "SELECT id, seq, started_at, ended_at, kind, media, size, state FROM jobs "
            "WHERE collection_channel_id=? AND digest=? ORDER BY seq DESC LIMIT 1",
            (collection_channel_id, digest),
        ).fetchone()
        row = bound if bound is not None else latest
        retry = (
            bound is None
            and latest is not None
            and latest["kind"] == "audio"
            and latest["state"] == "failed"
        )
        if row is not None:
            if (row["started_at"], row["kind"], row["media"], row["size"]) != (
                start,
                kind,
                media,
                size,
            ):
                raise IntakeConflict("recording content metadata conflict")
            asserted = row["ended_at"]
            if end is not None:
                if asserted is not None:
                    if asserted != end:
                        raise IntakeConflict("recording end conflict")
                else:
                    if latest is not None and row["seq"] != latest["seq"]:
                        raise IntakeConflict("recording end cannot be verified")
                    # Web-first: no end was asserted. Don't bind this claim until the
                    # worker has saved a decoded end for these same immutable bytes.
                    decoded = db.execute(
                        "SELECT json_extract(result, ?) FROM jobs WHERE id=?",
                        (f"$.{DECODED_END_KEY}", row["id"]),
                    ).fetchone()[0]
                    if not isinstance(decoded, str):
                        raise IntakeConflict("recording end cannot be verified")
                    try:
                        verified = datetime.fromisoformat(decoded)
                        if verified.utcoffset() != timedelta(
                            0
                        ) or verified <= datetime.fromisoformat(start):
                            raise ValueError
                    except ValueError:
                        raise IntakeStorageError("invalid saved recording end") from None
                    if abs(datetime.fromisoformat(end) - verified) > media_end_tolerance(
                        collection_channel_id, media
                    ):
                        raise IntakeConflict("recording end conflict")
                    # Record the first assertion on an active/reused job, never on a
                    # superseded failed generation.
                    if not retry:
                        db.execute("UPDATE jobs SET ended_at=? WHERE id=?", (end, row["id"]))
            elif retry:
                end = asserted

        duplicate = row is not None and not retry
        if blobs is not None and not (
            duplicate and row is not None and cls._has_material_reference(db, row["id"])
        ):
            name = digest + suffix
            try:
                with _verified_blob(blobs, name, digest, size):
                    pass
            except FileNotFoundError:
                if duplicate:
                    raise IntakeStorageError("accepted recording spool file is missing") from None
                # All code paths creating this destination are serialized by SQLite.
                os.rename(stage, name, src_dir_fd=blobs, dst_dir_fd=blobs)
            # Also required for a reused orphan from an interrupted earlier accept.
            os.fsync(blobs)
        if duplicate:
            assert row is not None
            job_id, state = row["id"], row["state"]
            eligible_phases = PHASES if phases is None else phases
            if (
                source_id is not None
                and bound is None
                and kind == "audio"
                and state == "succeeded"
                and eligible_phases
                and (original_id is not None or not cls._has_material_reference(db, job_id))
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processor_jobs'"
                ).fetchone()
            ):
                err_marks = ",".join("?" for _ in _RETRYABLE_PROCESSOR_ERRORS)
                phase_marks = ",".join("?" for _ in eligible_phases)
                revived = db.execute(
                    "UPDATE processor_jobs SET state='queued', attempts=0, ready_at=0, error=NULL "
                    f"WHERE job_id=? AND phase IN ({phase_marks}) "
                    "AND state='failed' AND result IS NULL "
                    f"AND error IN ({err_marks})",
                    (job_id, *eligible_phases, *_RETRYABLE_PROCESSOR_ERRORS),
                )
                if (
                    revived.rowcount > 0
                    and original_id is not None
                    and cls._has_material_reference(db, job_id)
                ):
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS material_processing_inputs ("
                        "job_id TEXT PRIMARY KEY REFERENCES jobs(id), "
                        "receipt_id TEXT NOT NULL UNIQUE)"
                    )
                    db.execute(
                        "INSERT INTO material_processing_inputs VALUES (?, ?) "
                        "ON CONFLICT(job_id) DO UPDATE SET receipt_id=excluded.receipt_id",
                        (job_id, original_id),
                    )
        else:
            job_id, state = new_id(), "queued" if kind == "audio" else "archived"
            db.execute(
                "INSERT INTO jobs (id, collection_channel_id, digest, size, kind, media, "
                "started_at, ended_at, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, collection_channel_id, digest, size, kind, media, start, end, state),
            )
        if source_id is not None and bound is None:
            db.execute(
                "INSERT INTO source_bindings VALUES (?, ?, ?, ?)",
                (collection_channel_id, source, source_id, job_id),
            )
        return Receipt(job_id, duplicate, state)

    @staticmethod
    def _install_split(db: sqlite3.Connection) -> int:
        # Arm before the first delivery, even when automatic processing is paused.
        # Existing combined jobs and a previously established split boundary survive.
        db.execute("""CREATE TABLE IF NOT EXISTS processor_cutover (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1), through_seq INTEGER NOT NULL
        )""")
        db.execute(
            "INSERT OR IGNORE INTO processor_cutover SELECT 1, COALESCE(MAX(seq), 0) FROM jobs"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS processor_selection (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id),
            speech INTEGER NOT NULL CHECK(speech IN (0,1)),
            ambient INTEGER NOT NULL CHECK(ambient IN (0,1))
        )""")
        return db.execute("SELECT through_seq FROM processor_cutover").fetchone()[0]

    @staticmethod
    def _freeze_processors(
        db: sqlite3.Connection, job_id: str, phases: tuple[RecordingPhase, ...]
    ) -> None:
        # Only an activated split spool has this table. Legacy installations keep
        # their combined jobs, and previously accepted duplicates are never changed.
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processor_selection'"
        ).fetchone():
            return
        db.execute(
            "INSERT INTO processor_selection VALUES (?,?,?)",
            (job_id, "speech" in phases, "ambient" in phases),
        )

    def original_id(self, job_id: str) -> str | None:
        with self._db() as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_references'"
            ).fetchone():
                return None
            row = db.execute(
                "SELECT receipt_id FROM material_references WHERE job_id=?", (job_id,)
            ).fetchone()
            if row and str(uuid.UUID(row[0])) != row[0]:
                raise IntakeStorageError("invalid stored original reference")
            return row[0] if row else None

    def processing_original_id(self, job_id: str) -> str | None:
        """Current retained input receipt for reading audio bytes without altering anchor paths."""
        with self._db() as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='material_processing_inputs'"
            ).fetchone():
                row = db.execute(
                    "SELECT receipt_id FROM material_processing_inputs WHERE job_id=?", (job_id,)
                ).fetchone()
                if row is not None:
                    if str(uuid.UUID(row[0])) != row[0]:
                        raise IntakeStorageError("invalid stored original reference")
                    return row[0]
        return self.original_id(job_id)

    def material_finished(self, source: str, receipt_id: str) -> bool:
        # A failed anchor is final. An unknown commit, paused stage or a missing
        # stage row must never allow the sole input to disappear.
        with self._db() as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processor_jobs'"
            ).fetchone():
                return False
            has_inputs = (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='material_processing_inputs'"
                ).fetchone()
                is not None
            )
            where_ref = (
                "EXISTS (SELECT 1 FROM material_references r "
                "WHERE r.job_id=j.id AND r.receipt_id=?)"
                if not has_inputs
                else "(EXISTS (SELECT 1 FROM material_references r "
                "WHERE r.job_id=j.id AND r.receipt_id=?) "
                "OR EXISTS (SELECT 1 FROM material_processing_inputs m "
                "WHERE m.job_id=j.id AND m.receipt_id=?))"
            )
            params = (source, receipt_id) if not has_inputs else (source, receipt_id, receipt_id)
            row = db.execute(
                """SELECT j.state, s.speech, s.ambient,
                (SELECT count(*) FROM processor_jobs p WHERE p.job_id=j.id
                 AND p.state IN ('succeeded','failed')
                 AND ((p.phase='speech' AND s.speech) OR (p.phase='ambient' AND s.ambient)))
                FROM jobs j
                JOIN processor_selection s ON s.job_id=j.id
                WHERE j.collection_channel_id=? AND """
                + where_ref,
                params,
            ).fetchone()
            return bool(
                row
                and (
                    row[0] == "failed" or (row[0] == "succeeded" and row[1] + row[2] == row[3] > 0)
                )
            )

    def material_status(self, source: str, receipt_id: str) -> dict[str, object] | None:
        """Resolve an already authorized account material, not an arbitrary spool ID."""
        with self._db() as db:
            row = db.execute(
                "SELECT job_id FROM source_bindings WHERE collection_channel_id=? "
                "AND source='source_material' AND source_id=?",
                (source, f"source-material-v1:{receipt_id}"),
            ).fetchone()
        return self.get(row[0]) if row else None

    def get(self, id: str) -> dict[str, object] | None:
        """Public status projection. No source metadata, file refs, or recognition results."""
        if not isinstance(id, str) or not is_id(id):
            return None
        with self._db() as db:
            row = db.execute("SELECT id, state, attempts, error FROM jobs WHERE id=?", (id,))
            match = row.fetchone()
            return None if match is None else self._public_status(db, (match,))[0]

    def _public_status(
        self, db: sqlite3.Connection, rows: Sequence[sqlite3.Row]
    ) -> list[dict[str, object]]:
        public = [dict(row) for row in rows]
        if (
            not public
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processor_jobs'"
            ).fetchone()
        ):
            return public
        by_id: dict[str, list[dict[str, object]]] = {}
        placeholders = ",".join("?" for _ in public)
        for item in db.execute(
            "SELECT job_id, phase, state, attempts, error FROM processor_jobs "
            f"WHERE job_id IN ({placeholders}) ORDER BY phase DESC",
            tuple(row["id"] for row in public),
        ):
            projection = dict(item)
            by_id.setdefault(projection.pop("job_id"), []).append(projection)
        for row in public:
            if row["id"] in by_id:
                row["processors"] = by_id[row["id"]]
        return public

    def recent_receipts(self) -> list[dict[str, object]]:
        """Exactly the public audio status fields, newest acceptance first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT id, state, attempts, error FROM jobs WHERE kind='audio' "
                "ORDER BY seq DESC LIMIT 25"
            )
            return self._public_status(db, rows.fetchall())

    def processing_ready(self) -> bool:
        """Read-only snapshot of a live worker's readiness lease, not a health check."""
        return self.ready_at(self.root)

    @staticmethod
    def ready_at(path: Path) -> bool:
        """Probe without initializing a missing spool or opening its database."""
        try:
            with _parent(path, ()) as (root, _):
                _private_directory(root)
                with os.fdopen(_open_file(root, _READY, 0o600), "rb") as marker:
                    if os.fstat(marker.fileno()).st_size != 0:
                        return False
                    try:
                        fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        with os.fdopen(_open_file(root, _LOCK, 0o600), "rb") as lock:
                            try:
                                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                            except BlockingIOError:
                                return True
        except (OSError, ChannelInputError, IntakeStorageError):
            pass
        return False

    def arm_new_uploads(self) -> None:
        """Trusted operator only: permanently exclude jobs already accepted in this spool.

        Serialize the watermark with acceptance, not capture time or wall time. A
        duplicate never acquires a new sequence. Re-arming preserves the original
        watermark so a restart or repeated operator command cannot skip new jobs.
        No existing job is modified. Jobs and their sequences are append-only.
        """
        with self._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS audio_cutover (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                skip_through INTEGER NOT NULL CHECK(skip_through>=0)
            ) STRICT""")
            db.execute("""INSERT INTO audio_cutover
                SELECT 1, coalesce(max(seq), 0) FROM jobs WHERE true
                ON CONFLICT(singleton) DO NOTHING""")

    def _cutover(self) -> int:
        with self._db() as db:
            if (
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_cutover'"
                ).fetchone()
                is None
            ):
                raise CutoverRequired("recording cutover is not armed")
            row = db.execute("SELECT skip_through FROM audio_cutover WHERE singleton=1").fetchone()
            if row is None or type(row[0]) is not int or row[0] < 0:
                raise IntakeStorageError("invalid recording cutover")
            return row[0]

    def published_audio_ref_id(self, id: str) -> str | None:
        """Internal join lookup; return an ID only after known native publication.

        This does not authorize read access to the job or record. The API must
        enforce intake ownership separately and read the record through Storage.
        """
        if not isinstance(id, str) or not is_id(id):
            return None
        with self._db() as db:
            row = db.execute(
                "SELECT json_extract(result, ?) FROM jobs WHERE id=? AND kind='audio' "
                "AND state='succeeded'",
                (f"$.{PUBLISHED_AUDIO_REF_KEY}", id),
            ).fetchone()
        return row[0] if row and isinstance(row[0], str) and is_id(row[0]) else None

    def published_gaps(self, id: str) -> list[list[str]]:
        """Private UTC ranges, only for a confirmed publication in this account."""
        with self._db() as db:
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processor_jobs'"
            ).fetchone():
                processed = db.execute(
                    "SELECT json_extract(result, '$.recognition_gaps') FROM processor_jobs "
                    "WHERE job_id=? AND phase='speech' AND state='succeeded'",
                    (id,),
                ).fetchone()
                if processed:
                    return json.loads(processed[0]) if processed[0] else []
            row = db.execute(
                "SELECT json_extract(result, '$.recognition_gaps') FROM jobs "
                "WHERE id=? AND kind='audio' AND state='succeeded'",
                (id,),
            ).fetchone()
        return json.loads(row[0]) if row and row[0] else []

    @contextmanager
    def worker(self, *, after: int = 0, recover: bool = True) -> Iterator[RecordingWorker]:
        """An authorized module activation may narrow, never widen, the armed range."""
        if type(after) is not int or not 0 <= after < 2**63:
            raise IntakeStorageError("invalid activation boundary")
        with self._directories() as (root, _):
            with suppress(FileExistsError):
                os.close(_create_file(root, _LOCK))
            fd = _open_file(root, _LOCK, 0o600)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise WorkerBusy("recording spool already has a worker") from None
                worker = RecordingWorker(self, lock_root=root, after=after)
                if recover:
                    worker._recover()
                try:
                    yield worker
                finally:
                    worker._active = False
                    # Even a misnested readiness context cannot outlive this lock.
                    if worker._withdraw_ready is not None:
                        worker._withdraw_ready()
            finally:
                os.close(fd)


class ProcessingRetry(RuntimeError):
    """A trusted prepare callback can explicitly request a bounded, safe retry."""


class ProcessingInterrupted(RuntimeError):
    """Cooperative stop before commit; return claim to queued without burning an attempt."""


class PublicationRejected(RuntimeError):
    """A trusted publisher has positive evidence that its batch was rejected atomically."""


class RecordingDurationMismatch(ValueError):
    """The source's asserted end falls outside the decoded duration tolerance."""


def _preparation_error(kind: type[Exception] | None, fallback: str) -> str:
    # Only fixed categories, never exception messages, paths or decoder output.
    from ear_adapter.recognition_decode import RecognitionDecodeError

    if kind is RecognitionDecodeError:
        return "audio_decode_failed"
    if kind is RecordingDurationMismatch:
        return "audio_duration_mismatch"
    return fallback


@dataclass(frozen=True, slots=True, repr=False)
class RecordingJob:
    """Private worker descriptor; content path is relative to the intake root."""

    id: str
    collection_channel_id: str = field(kw_only=True)
    started_at: str
    ended_at: str | None  # Source assertion, never the worker-derived publication boundary.
    media_type: str
    relative_path: str
    sha256: str
    size: int
    attempt: int
    _owner: object = field(repr=False, compare=False)
    sequence: int = field(default=0, kw_only=True, compare=False)


def _result_wire(result: dict[str, object]) -> str:
    try:
        if type(result) is not dict:
            raise ValueError
        wire = json.dumps(result, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        if len(wire) > _MAX_RESULT_BYTES:
            raise ValueError
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise IntakeInvalid("invalid recording result") from None
    return wire


type _Result = dict[str, object]
type _Prepare = Callable[[RecordingJob, BinaryIO], _Result]
type _Publish = Callable[[RecordingJob, _Result], None]
type _Finish = Literal["succeeded", "failed", "retry", "blocked"]
type _StagePrepare = Callable[[RecordingJob, BinaryIO, RecordingPhase, _Result], _Result]
type _StagePublish = Callable[[RecordingJob, _Result, RecordingPhase], None]


class RecordingWorker:
    """Create with RecordingIntake.worker(); serialize calls in one worker loop."""

    def __init__(
        self, intake: RecordingIntake, *, lock_root: int | None = None, after: int = 0
    ) -> None:
        self._intake = intake
        self._skip_through = max(intake._cutover(), after)
        self._lease = object()
        self._runnable = PHASES
        self._claim_after = self._skip_through
        self._split_through: int | None = None
        self._active = True
        self._lock_root = lock_root
        self._withdraw_ready: Callable[[], None] | None = None

    @contextmanager
    def advertise_ready(self) -> Iterator[Callable[[], None]]:
        """Trusted watch loop only, after its preflights; yield a stop/drain hook."""
        self._require_active()
        root = self._lock_root
        if root is None or self._withdraw_ready is not None:
            raise IntakeStorageError("recording worker readiness lease unavailable")
        with _safe_io():
            # Publish a fresh locked inode atomically. Readers only open the fixed
            # name, so their shared probes never contend with a writer acquiring
            # readiness. Stale files (even after SIGKILL or reboot) hold no lock.
            with suppress(FileNotFoundError):
                os.unlink(_READY_NEXT, dir_fd=root)
            with os.fdopen(_create_file(root, _READY_NEXT), "wb") as marker:
                try:
                    fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.replace(_READY_NEXT, _READY, src_dir_fd=root, dst_dir_fd=root)
                except BaseException:
                    with suppress(FileNotFoundError):
                        os.unlink(_READY_NEXT, dir_fd=root)
                    raise

                # Release-only and idempotent, including from the signal handler.
                # The non-inheritable descriptor remains open until context exit.
                def withdraw() -> None:
                    with suppress(OSError):
                        fcntl.flock(marker, fcntl.LOCK_UN)

                self._withdraw_ready = withdraw
                try:
                    yield withdraw
                finally:
                    withdraw()
                    self._withdraw_ready = None

    def _require_active(self) -> None:
        if not self._active:
            raise IntakeStorageError("recording worker is no longer active")

    def _require_job(self, job: RecordingJob) -> None:
        self._require_active()
        if not isinstance(job, RecordingJob) or job._owner is not self._lease:
            raise IntakeStorageError("invalid recording worker claim")

    def _recover(self) -> None:
        with self._intake._db(write=True) as db:
            db.execute(
                "UPDATE jobs SET state='blocked', error='commit_unknown' "
                "WHERE seq>? AND kind='audio' AND state='committing'",
                (self._skip_through,),
            )
            db.execute(
                "UPDATE jobs SET state='failed', error='retry_exhausted' "
                "WHERE seq>? AND kind='audio' AND state='processing' AND attempts>=?",
                (self._skip_through, _MAX_ATTEMPTS),
            )
            db.execute(
                "UPDATE jobs SET state='queued', ready_at=0, error='interrupted' "
                "WHERE seq>? AND kind='audio' AND state='processing'",
                (self._skip_through,),
            )

    def enable_split_processors(
        self, *, recover: bool, runnable: tuple[RecordingPhase, ...] = PHASES
    ) -> int:
        """Install additive state under the worker lease. Existing receipts keep their pipeline."""
        self._require_active()
        with self._intake._db(write=True) as db:
            through = self._intake._install_split(db)
            self._runnable = runnable
            # A legacy combined batch cannot safely run just one phase. Hold it
            # intact until both are permitted, without head-of-line blocking.
            self._claim_after = (
                self._skip_through
                if set(runnable) == set(PHASES)
                else max(self._skip_through, through)
            )
            db.execute("""CREATE TABLE IF NOT EXISTS processor_jobs (
                job_id TEXT NOT NULL REFERENCES jobs(id),
                phase TEXT NOT NULL CHECK (phase IN ('speech', 'ambient')),
                state TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                ready_at REAL NOT NULL DEFAULT 0,
                error TEXT, result TEXT,
                PRIMARY KEY(job_id, phase)
            )""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS processor_ready "
                "ON processor_jobs(ready_at) WHERE state='queued'"
            )
            if recover:
                self._recover_processors(db)
            self._split_through = through
            return through

    def _recover_processors(self, db: sqlite3.Connection) -> None:
        for phase in self._runnable:
            db.execute(
                "UPDATE processor_jobs SET state='blocked', error='commit_unknown' "
                "WHERE state='committing' AND phase=?",
                (phase,),
            )
            db.execute(
                "UPDATE processor_jobs SET state='failed', error='retry_exhausted' "
                "WHERE state='processing' AND attempts>=? AND phase=?",
                (_MAX_ATTEMPTS, phase),
            )
            db.execute(
                "UPDATE processor_jobs SET state='queued', ready_at=0, error='interrupted' "
                "WHERE state='processing' AND phase=?",
                (phase,),
            )

    @staticmethod
    def _enqueue_processors(db: sqlite3.Connection, job_id: str, result: _Result) -> None:
        if SPLIT_SETTINGS_KEY in result:
            # Pre-upgrade anchors had both stages implicitly enabled. Selection
            # lives beside the job, so retries and commit-proof recovery see it too.
            selection = None
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='processor_selection'"
            ).fetchone():
                selection = db.execute(
                    "SELECT speech,ambient FROM processor_selection WHERE job_id=?", (job_id,)
                ).fetchone()
            db.executemany(
                "INSERT OR IGNORE INTO processor_jobs(job_id, phase) VALUES (?, ?)",
                ((job_id, phase) for phase in PHASES if selection is None or selection[phase]),
            )

    def run_processor(self, prepare: _StagePrepare, publish: _StagePublish) -> bool:
        """Claim and publish one derived task with its own durable fence."""
        self._require_active()
        with self._intake._db(write=True) as db:
            row = db.execute(
                "SELECT jobs.*, p.phase, p.attempts AS stage_attempt, p.result AS stage_result "
                "FROM processor_jobs AS p JOIN jobs ON jobs.id=p.job_id "
                "WHERE jobs.state='succeeded' AND jobs.seq>? "
                "AND p.state='queued' AND p.ready_at<=? "
                "AND p.phase IN (SELECT value FROM json_each(?)) "
                "ORDER BY jobs.seq, p.phase DESC LIMIT 1",
                (self._skip_through, time.time(), json.dumps(self._runnable)),
            ).fetchone()
            if row is None:
                return False
            phase: RecordingPhase = row["phase"]
            attempt = row["stage_attempt"] + 1
            job = self._descriptor(row, attempt)
            db.execute(
                "UPDATE processor_jobs SET state='processing', attempts=?, error=NULL "
                "WHERE job_id=? AND phase=?",
                (attempt, job.id, phase),
            )
        ready_at = 0.0
        result = row["stage_result"]
        error = None
        if result is None:
            try:
                with self.open_audio(job, phase=phase) as audio:
                    prepared = prepare(job, audio, phase, json.loads(row["result"]))
                result = _result_wire(prepared)
            except IntakeStorageError:
                raise
            except ProcessingInterrupted:
                with self._intake._db(write=True) as db:
                    db.execute(
                        "UPDATE processor_jobs SET attempts=attempts-1, state='queued', "
                        "ready_at=0, error='interrupted' "
                        "WHERE job_id=? AND phase=? AND state='processing' AND attempts=?",
                        (job.id, phase, attempt),
                    )
                return False
            except PublicationRejected:
                error = "processing_failed"
            except Exception as exc:
                if attempt < _MAX_ATTEMPTS:
                    error = "processing_retry"
                    ready_at = time.time() + 2**attempt
                else:
                    error = _preparation_error(type(exc), "retry_exhausted")
        else:
            with self.open_audio(job, phase=phase):
                pass
        if error is None:
            assert result is not None
            with self._intake._db(write=True) as db:
                db.execute(
                    "UPDATE processor_jobs SET state='committing', result=? "
                    "WHERE job_id=? AND phase=? AND attempts=? AND state='processing'",
                    (result, job.id, phase, attempt),
                )
            try:
                publish(job, json.loads(result), phase)
            except PublicationRejected:
                error = "publication_rejected"
            except Exception:
                error = "commit_unknown"
        state = {
            None: "succeeded",
            "processing_retry": "queued",
            "commit_unknown": "blocked",
        }.get(error, "failed")
        with self._intake._db(write=True) as db:
            db.execute(
                "UPDATE processor_jobs SET state=?, error=?, ready_at=? "
                "WHERE job_id=? AND phase=? AND attempts=?",
                (state, error, ready_at, job.id, phase, attempt),
            )
        return True

    def reconcile_split_anchor(self, verify: Callable[[RecordingJob, _Result], bool]) -> bool:
        """Recover the prerequisite publication without retrying an ambiguous write."""
        self._require_active()
        with self._intake._db(write=True) as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE seq>? AND kind='audio' AND state='blocked' "
                "AND error='commit_unknown' AND ready_at<=? AND json_type(result, ?)='object' "
                "ORDER BY ready_at, seq LIMIT 1",
                (self._skip_through, time.time(), f"$.{SPLIT_SETTINGS_KEY}"),
            ).fetchone()
            if row is None:
                return False
            db.execute("UPDATE jobs SET ready_at=? WHERE id=?", (time.time() + 60, row["id"]))
        try:
            return self.reconcile_publication(row["id"], verify)
        except IntakeStorageError:
            raise
        except Exception:
            return False

    def reconcile_processor(
        self, verify: Callable[[RecordingJob, _Result, RecordingPhase], bool]
    ) -> bool:
        """Resolve one unknown commit by proof only. An absent proof never authorizes replay."""
        self._require_active()
        with self._intake._db(write=True) as db:
            row = db.execute(
                "SELECT jobs.*, p.phase, p.attempts AS stage_attempt, p.result AS stage_result "
                "FROM processor_jobs AS p JOIN jobs ON jobs.id=p.job_id "
                "WHERE jobs.seq>? AND p.state='blocked' AND p.ready_at<=? "
                "AND p.phase IN (SELECT value FROM json_each(?)) "
                "ORDER BY p.ready_at, jobs.seq LIMIT 1",
                (self._skip_through, time.time(), json.dumps(self._runnable)),
            ).fetchone()
            if row is None:
                return False
            job = self._descriptor(row, row["stage_attempt"])
            phase: RecordingPhase = row["phase"]
            db.execute(
                "UPDATE processor_jobs SET ready_at=? WHERE job_id=? AND phase=?",
                (time.time() + 60, job.id, phase),
            )
        try:
            confirmed = verify(job, json.loads(row["stage_result"]), phase)
        except Exception:
            return False
        if not confirmed:
            return False
        with self._intake._db(write=True) as db:
            db.execute(
                "UPDATE processor_jobs SET state='succeeded', error=NULL, ready_at=0 "
                "WHERE job_id=? AND phase=? AND state='blocked'",
                (job.id, phase),
            )
        return True

    def claim(self) -> RecordingJob | None:
        """Atomically claim one ready, post-cutover audio job; never an archived Context."""
        self._require_active()
        with self._intake._db(write=True) as db:
            job = db.execute(
                "SELECT * FROM jobs WHERE state='queued' AND seq>? AND kind='audio' "
                "AND ready_at<=? ORDER BY seq LIMIT 1",
                (self._claim_after, time.time()),
            ).fetchone()
            if job is None:
                return None
            attempt = job["attempts"] + 1
            db.execute(
                "UPDATE jobs SET state='processing', attempts=?, error=NULL WHERE id=?",
                (attempt, job["id"]),
            )
            return self._descriptor(job, attempt)

    def _descriptor(self, job: sqlite3.Row, attempt: int) -> RecordingJob:
        media = job["media"]
        if media not in _AUDIO or job["kind"] != "audio":
            raise IntakeStorageError("invalid stored recording media")
        reference = self._intake.original_id(job["id"])
        return RecordingJob(
            job["id"],
            job["started_at"],
            job["ended_at"],
            media,
            f"materials/{reference}/content{_AUDIO[media]}"
            if reference
            else f"{_BLOBS}/{_blob_name(job['digest'], media)}",
            job["digest"],
            job["size"],
            attempt,
            self._lease,
            collection_channel_id=job["collection_channel_id"],
            sequence=job["seq"],
        )

    def reconcile_publication(
        self, job_id: str, verify: Callable[[RecordingJob, _Result], bool]
    ) -> bool:
        """Operator-selected job only. The trusted verifier must be read-only.

        Use worker(recover=False) to avoid touching unrelated interrupted work.
        Hold the worker lease, not a SQLite transaction, across the Storage lookup.
        """
        self._require_active()
        predicate = (
            "id=? AND seq>? AND kind='audio' AND state='blocked' "
            "AND error='commit_unknown' AND result IS NOT NULL"
        )
        with self._intake._db() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE " + predicate, (job_id, self._skip_through)
            ).fetchone()
        if row is None:
            return False
        job = self._descriptor(row, row["attempts"])
        if verify(job, json.loads(row["result"])) is not True:
            return False
        self._require_job(job)
        with self._intake._db(write=True) as db:
            changed = db.execute(
                "UPDATE jobs SET state='succeeded', error=NULL WHERE "
                + predicate
                + " AND attempts=? AND result=?",
                (job.id, self._skip_through, job.attempt, row["result"]),
            )
            if changed.rowcount == 1:
                self._enqueue_processors(db, job.id, json.loads(row["result"]))
                return True
            return False

    @contextmanager
    def open_audio(
        self, job: RecordingJob, *, phase: RecordingPhase | None = None
    ) -> Iterator[BinaryIO]:
        """A verified readonly stream, kept open for one pre-publication callback."""
        self._require_job(job)
        reference = self._intake.processing_original_id(job.id)
        if reference is not None:
            with self._intake._reference_stream() as (stage, audio):
                try:
                    reader = _reader.get()
                    if reader is None:
                        raise IntakeStorageError("original reader unavailable")
                    reader(job.collection_channel_id, reference, job.sha256, job.size, stage)
                    stage.seek(0)
                    if _copy(stage, None, job.size) != (job.sha256, job.size):
                        raise IntakeStorageError("invalid original bytes")
                except Exception:
                    # Failure before any model call or publication is not a failed
                    # recognition attempt. Back off, keeping the original pinned.
                    with self._intake._db(write=True) as db:
                        query = (
                            "UPDATE jobs SET attempts=attempts-1,state='queued',ready_at=? "
                            "WHERE id=? AND state='processing' AND attempts=?"
                        )
                        args = (time.time() + 30, job.id, job.attempt)
                        if phase is None:
                            db.execute(query, args)
                        else:
                            db.execute(
                                "UPDATE processor_jobs SET attempts=attempts-1,"
                                "state='queued',ready_at=? WHERE job_id=? AND state='processing' "
                                "AND attempts=? AND phase=?",
                                (*args, phase),
                            )
                    raise IntakeStorageError("original reader unavailable") from None
                yield audio
            return
        with (
            self._intake._directories() as (_, blobs),
            _verified_blob(
                blobs, _blob_name(job.sha256, job.media_type), job.sha256, job.size
            ) as file,
        ):
            yield file

    def get_result(self, id: str) -> _Result | None:
        """Private persisted result, available even for blocked jobs. Never serve via HTTP."""
        self._require_active()
        with self._intake._db() as db:
            row = db.execute("SELECT result FROM jobs WHERE id=?", (id,)).fetchone()
            if row is None or row["result"] is None:
                return None
            return json.loads(row["result"])

    def save_result(self, job: RecordingJob, result: _Result) -> None:
        """Freeze the bounded JSON result; it survives retries and commit uncertainty."""
        self._require_job(job)
        wire = _result_wire(result)
        with self._intake._db(write=True) as db:
            changed = db.execute(
                "UPDATE jobs SET result=? WHERE id=? AND attempts=? "
                "AND state='processing' AND result IS NULL",
                (wire, job.id, job.attempt),
            )
            if changed.rowcount != 1:
                raise IntakeStorageError("recording claim cannot save a new result")

    def begin_commit(self, job: RecordingJob) -> None:
        """Durably fence before the first call that may change authoritative storage."""
        self._require_job(job)
        with self._intake._db(write=True) as db:
            changed = db.execute(
                "UPDATE jobs SET state='committing' WHERE id=? AND attempts=? "
                "AND state='processing' AND result IS NOT NULL",
                (job.id, job.attempt),
            )
            if changed.rowcount != 1:
                raise IntakeStorageError("recording claim cannot begin publication")

    def finish(self, job: RecordingJob, *, state: _Finish) -> None:
        """Set a terminal state or retry *before* committing. Stale claims fail closed.

        In `committing`, success/rejection must be known; otherwise use `blocked`.
        """
        self._finish(job, state=state)

    def _finish(
        self, job: RecordingJob, *, state: _Finish, failure: type[Exception] | None = None
    ) -> None:
        self._require_job(job)
        if state not in ("succeeded", "failed", "retry", "blocked"):
            raise IntakeInvalid("invalid recording finish state")
        with self._intake._db(write=True) as db:
            claimed = db.execute(
                "SELECT state, result, result IS NOT NULL AS saved FROM jobs "
                "WHERE id=? AND attempts=?",
                (job.id, job.attempt),
            ).fetchone()
            if claimed is None or claimed["state"] not in ("processing", "committing"):
                raise IntakeStorageError("recording claim is not current")
            committing = claimed["state"] == "committing"
            if (
                (committing and state == "retry")
                or (not committing and state == "blocked")
                or (state == "succeeded" and not claimed["saved"])
            ):
                raise IntakeStorageError("invalid recording claim transition")
            delay = 0
            error = None
            next_state = state
            if state == "retry":
                if job.attempt >= _MAX_ATTEMPTS:
                    next_state, error = "failed", "retry_exhausted"
                else:
                    next_state, error = "queued", "processing_retry"
                    delay = 2**job.attempt
            elif state == "failed":
                error = "publication_rejected" if committing else "processing_failed"
                # Keep the established error code for legacy combined jobs.
                if (
                    not committing
                    and self._split_through is not None
                    and job.sequence > self._split_through
                ):
                    error = _preparation_error(failure, error)
            elif state == "blocked":
                error = "commit_unknown"
            db.execute(
                "UPDATE jobs SET state=?, error=?, ready_at=? WHERE id=?",
                (next_state, error, time.time() + delay if delay else 0, job.id),
            )
            if state == "succeeded":
                self._enqueue_processors(db, job.id, json.loads(claimed["result"]))

    def run_one(self, prepare: _Prepare, publish: _Publish | None = None) -> bool:
        """Process one claim; callbacks are trusted and must not log their inputs.

        Prepare may recognize/decode/read authoritative storage but must NEVER
        write it. Publish performs the authoritative write and returns None only
        on known success. Exceptions after the fence block (except an explicit
        PublicationRejected). No arbitrary exception text is retained.
        """
        job = self.claim()
        if job is None:
            return False
        result = self.get_result(job.id)
        if result is None:
            try:
                with self.open_audio(job) as stream:
                    prepared = prepare(job, stream)
                self.save_result(job, prepared)
            except ProcessingRetry:
                self.finish(job, state="retry")
                return True
            except ProcessingInterrupted:
                with self._intake._db(write=True) as db:
                    db.execute(
                        "UPDATE jobs SET attempts=attempts-1, state='queued', "
                        "ready_at=0, error='interrupted' "
                        "WHERE id=? AND state='processing' AND attempts=?",
                        (job.id, job.attempt),
                    )
                return False
            except IntakeStorageError:
                # Leave an interrupted pre-commit claim recoverable on worker restart.
                raise
            except Exception as exc:
                self._finish(job, state="failed", failure=type(exc))
                return True
            # Use the committed serialization even in the uninterrupted case.
            result = self.get_result(job.id)
            if result is None:
                raise IntakeStorageError("recording result was not saved")
        elif publish is not None:
            # Prepared results survive crashes, but the authoritative path must
            # still refer to the very same immutable bytes before publishing them.
            with self.open_audio(job):
                pass
        if publish is None and PUBLISHED_AUDIO_REF_KEY in result:
            self.finish(job, state="failed")
            return True
        if publish is not None:
            self.begin_commit(job)
            try:
                if publish(job, result) is not None:
                    raise ValueError
            except PublicationRejected:
                self.finish(job, state="failed")
                return True
            except Exception:
                self.finish(job, state="blocked")
                return True
        self.finish(job, state="succeeded")
        return True
