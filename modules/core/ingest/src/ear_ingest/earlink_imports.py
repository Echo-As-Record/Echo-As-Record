"""EarLink import validation and durable native receipts.

Validation adapted from EAR-Desktop tools/earlink/recording_imports.py,
commit 5725935ad1a6a9f288d0d872293ef21f5519e17c (same organization).
"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ear_adapter.recording_intake import RecordingIntake
from earlink import FileInfo, ProtocolError  # pyright: ignore[reportMissingImports]
from earlink.wire import MAX_FRAME, TRANSFER_ID, valid  # pyright: ignore[reportMissingImports]

from ear_ingest import native

MAX_TIMESTAMP = 253402300799999
MAX_AUDIO_BYTES = 256 * 1024**2
MAX_CONTEXT_BYTES = 32 * 1024**2
AUDIO = "recording.m4a"
CONTEXT = "context.jsonl.gz"


class ImportRejected(Exception):
    """An import that cannot proceed, identified by its application error code."""


def recording_request(args: object) -> dict:
    if not isinstance(args, dict):
        raise ImportRejected("invalid_recording")
    job_id, start, end, audio, context = (
        args.get(key) for key in ("id", "started_at_ms", "ended_at_ms", "audio", "context")
    )
    if (
        not valid(TRANSFER_ID, job_id)
        or not valid(TRANSFER_ID, audio)
        or type(start) is not int
        or type(end) is not int
        or not 0 <= start <= end <= MAX_TIMESTAMP
        or (context is not None and (not valid(TRANSFER_ID, context) or audio == context))
    ):
        raise ImportRejected("invalid_recording")
    return {
        "id": job_id,
        "started_at_ms": start,
        "ended_at_ms": end,
        "audio": audio,
        "context": context,
    }


def _local_json(path: Path) -> dict:
    if path.resolve() != path or not path.is_file():
        raise FileNotFoundError(path.name)
    with path.open("rb") as source:
        body = source.read(MAX_FRAME + 1)
    if len(body) > MAX_FRAME:
        raise ValueError("Local metadata exceeds the frame limit")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError("Local metadata must be an object")
    return value


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _copy_attachment(inbox: Path, file_id: str, output: Path, *, audio: bool) -> FileInfo:
    directory = inbox / file_id
    try:
        info = FileInfo.parse(_local_json(directory / "metadata.json"))
        if info.id != file_id:
            raise ImportRejected("invalid_recording")
        origin = directory / "files" / info.name
        if origin.resolve() != origin or not origin.is_file():
            raise ImportRejected("missing_files")
        suffix, limit = (".m4a", MAX_AUDIO_BYTES) if audio else (".jsonl.gz", MAX_CONTEXT_BYTES)
        if not info.name.lower().endswith(suffix) or not 18 <= info.size <= limit:
            raise ImportRejected("invalid_recording")
    except FileNotFoundError as exc:
        raise ImportRejected("missing_files") from exc
    except (ValueError, ProtocolError) as exc:
        raise ImportRejected("invalid_recording") from exc

    digest = hashlib.sha256()
    with origin.open("rb") as source, output.open("xb") as destination:
        header = source.read(12)
        if len(header) != 12 or (
            header[4:8] != b"ftyp" if audio else header[:3] != b"\x1f\x8b\x08"
        ):
            raise ImportRejected("invalid_recording")
        source.seek(0)
        remaining = info.size
        while remaining:
            block = source.read(min(remaining, 1024**2))
            if not block:
                raise ImportRejected("invalid_recording")
            destination.write(block)
            digest.update(block)
            remaining -= len(block)
        if source.read(1) or digest.hexdigest() != info.sha256:
            raise ImportRejected("invalid_recording")
        destination.flush()
        os.fsync(destination.fileno())
    return info


@dataclass(frozen=True)
class Device:
    account: str
    device: str
    root: Path
    after: datetime


class Imports:
    """Single service writer. Keep intent across partial intake; never roll back accepted blobs."""

    def __init__(self, root: Path):
        self.root = root
        self.staging = root / "staging"
        self.staging.mkdir(mode=0o700, exist_ok=True)
        if self.staging.resolve() != self.staging:
            raise ValueError("unsafe staging directory")
        for pending in self.staging.glob(".pending-*"):
            if pending.is_dir() and not pending.is_symlink():
                shutil.rmtree(pending)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS imports (
                account TEXT, device TEXT, id TEXT, manifest TEXT NOT NULL,
                receipts TEXT, PRIMARY KEY(account,device,id))""")
        _sync_directory(root)

    def connect(self):
        db = sqlite3.connect(self.root / "imports.sqlite3")
        db.execute("PRAGMA synchronous=EXTRA")
        return closing(db)

    def accept(self, peer: str, device: Device, request: dict) -> dict:
        start = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=request["started_at_ms"])
        end = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=request["ended_at_ms"])
        if start < device.after:
            raise ImportRejected("invalid_recording")
        key = (device.account, device.device, request["id"])
        # Pin the complete request before either attachment can enter the native queue.
        # In particular, an optional Context cannot be silently dropped on partial retry.
        with self.connect() as db:
            row = db.execute(
                "SELECT manifest,receipts FROM imports WHERE account=? AND device=? AND id=?", key
            ).fetchone()
        if row:
            old = json.loads(row[0])
            if (
                old["request"] != request
                or old["endpoint"] != peer
                or old["root"] != str(device.root)
            ):
                raise ImportRejected("conflict")
        with tempfile.TemporaryDirectory(prefix=".pending-", dir=self.staging) as directory:
            stage = Path(directory)
            inbox = self.root / "received" / peer
            audio = _copy_attachment(inbox, request["audio"], stage / AUDIO, audio=True)
            context = None
            if request["context"] is not None:
                context = _copy_attachment(inbox, request["context"], stage / CONTEXT, audio=False)
            manifest = json.dumps(
                {
                    "request": request,
                    "endpoint": peer,
                    "root": str(device.root),
                    "audio": audio.frame(),
                    "context": context.frame() if context else None,
                },
                sort_keys=True,
            )
            if row:
                if row[0] != manifest:
                    raise ImportRejected("conflict")
                if row[1] is not None:
                    return json.loads(row[1])
            else:
                with self.connect() as db, db:
                    db.execute("INSERT INTO imports VALUES (?,?,?,?,NULL)", (*key, manifest))
            intake = RecordingIntake(device.root, context_max_bytes=MAX_CONTEXT_BYTES)
            receipts = {}
            for name, kind, media in (
                (AUDIO, "richVoice", "audio/mp4"),
                (CONTEXT, "phoneContext", "application/gzip"),
            ):
                if name == CONTEXT and context is None:
                    continue
                with (stage / name).open("rb") as stream:
                    receipts[kind] = native.accept(
                        intake,
                        stream,
                        root=device.root,
                        device=device.device,
                        group=request["id"],
                        index=0,
                        record_type=kind,
                        start=start,
                        end=end if end > start else None,
                        media=media,
                    )
            with self.connect() as db, db:
                db.execute(
                    "UPDATE imports SET receipts=? WHERE account=? AND device=? AND id=?",
                    (json.dumps(receipts, sort_keys=True), *key),
                )
            return receipts

    def recent(self) -> list[dict]:
        with self.connect() as db:
            return [
                {
                    "account": a,
                    "device": d,
                    "id": i,
                    "imported": r is not None,
                    "receipts": json.loads(r) if r else None,
                }
                for a, d, i, r in db.execute(
                    "SELECT account,device,id,receipts FROM imports ORDER BY rowid DESC LIMIT 20"
                )
            ]
