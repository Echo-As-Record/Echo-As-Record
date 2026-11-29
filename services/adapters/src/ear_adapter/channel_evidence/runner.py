"""Opt-in, single-channel file submission. No upstream reads or old storage writes."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Generator, Iterable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import httpx
from ear_contracts import NewRawRecord, RawRecord, is_id
from pydantic import TypeAdapter

from .config import INTAKE_PATH, ChannelConfig
from .projection import PROJECTORS, ChannelError, Record

MAX_LINE_BYTES = 2 * 1024 * 1024
_RECORD = TypeAdapter(RawRecord | NewRawRecord)


def read_records(path: Path) -> Generator[Record]:
    """Read one explicitly selected UTF-8 NDJSON file of RawRecord/NewRawRecord values."""
    try:
        with path.open("rb") as stream:
            line = 0
            while raw := stream.readline(MAX_LINE_BYTES + 1):
                line += 1
                if len(raw) > MAX_LINE_BYTES:
                    raise ChannelError(f"input line {line} exceeds the size limit")
                if raw.strip():
                    try:
                        yield _RECORD.validate_json(raw)
                    except (ValueError, RecursionError):
                        raise ChannelError(f"invalid normalized record at line {line}") from None
    except OSError:
        raise ChannelError("cannot read the selected input file") from None


def _private_file(config: ChannelConfig) -> Path:
    root = config.checkpoint_dir
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ChannelError("checkpoint directory is not private")
    path = root / f"{config.channel}.sqlite3"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise ChannelError("checkpoint file is not private")
    finally:
        os.close(fd)
    return path


def _bind(db: sqlite3.Connection, config: ChannelConfig) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS binding (id INTEGER PRIMARY KEY, lane, origin)")
        db.execute(
            "INSERT OR IGNORE INTO binding VALUES (1, ?, ?)", (config.channel, config.intake_url)
        )
        if db.execute("SELECT lane, origin FROM binding WHERE id = 1").fetchone() != (
            config.channel,
            config.intake_url,
        ):
            raise ChannelError("checkpoint belongs to a different channel or intake origin")
        db.execute("""CREATE TABLE IF NOT EXISTS delivered (
            source_id TEXT NOT NULL, revision TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY (source_id, revision)
        )""")


def _acknowledged(result: httpx.Response) -> bool:
    expected = {200: "deduplicated", 201: "written"}.get(result.status_code)
    if expected is None:
        return False
    raw = bytearray()
    for chunk in result.iter_bytes(chunk_size=4096):
        raw.extend(chunk)
        if len(raw) >= 4096:
            return False
    try:
        receipt = json.loads(raw)
    except (ValueError, RecursionError):
        return False
    return (
        isinstance(receipt, dict)
        and receipt.get("outcome") == expected
        and is_id(receipt.get("id"))
    )


def _post(client: httpx.Client, config: ChannelConfig, body: bytes) -> None:
    for attempt in range(config.attempts):
        try:
            with client.stream(
                "POST",
                config.intake_url + INTAKE_PATH,
                content=body,
                headers={
                    "Authorization": "Bearer " + config.token,
                    "Content-Type": "application/json",
                    "X-Ear-Source-Channel": config.channel,
                    "Accept-Encoding": "identity",
                },
            ) as result:
                status = result.status_code
                if result.is_success:
                    if _acknowledged(result):
                        return
                elif status not in {408, 429} and not 500 <= status <= 599:
                    raise ChannelError(f"intake rejected submission (HTTP {status})")
        except (httpx.TransportError, httpx.DecodingError):
            pass
        if attempt + 1 < config.attempts:
            time.sleep(0.25 * 2**attempt)
    raise ChannelError("intake unavailable or acknowledgement unknown; rerun the selected input")


@dataclass(slots=True)
class Report:
    acknowledged: int = 0
    already_acknowledged: int = 0
    skipped: int = 0


def run_records(
    config: ChannelConfig,
    records: Iterable[Record],
    *,
    transport: httpx.BaseTransport | None = None,
) -> Report:
    """Submit one chosen lane. Resume by replaying the same records after failure.

    Acknowledgements are committed per revision; a lost acknowledgement can cause a
    repeated POST of the exact same wire payload. The receiving intake must be idempotent.
    """
    project = PROJECTORS[config.channel]
    report = Report()
    try:
        with (
            closing(sqlite3.connect(_private_file(config))) as db,
            httpx.Client(
                timeout=config.timeout,
                trust_env=False,
                follow_redirects=False,
                transport=transport,
            ) as client,
        ):
            _bind(db, config)
            for index, row in enumerate(records, 1):
                try:
                    item = project(row)
                    if item is None:
                        report.skipped += 1
                        continue
                    body = item.model_dump_json().encode("utf-8")
                    digest = hashlib.sha256(body).hexdigest()
                    key = (item.source_id, str(item.revision))
                    # Serialize same-lane writers through the remote acknowledgement.
                    # No transaction spans another channel's checkpoint or network request.
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        old = db.execute(
                            "SELECT digest FROM delivered WHERE source_id = ? AND revision = ?", key
                        ).fetchone()
                        if old is not None:
                            if old != (digest,):
                                raise ChannelError("same source revision has different evidence")
                            report.already_acknowledged += 1
                            continue
                        _post(client, config, body)
                        db.execute("INSERT INTO delivered VALUES (?, ?, ?)", (*key, digest))
                    report.acknowledged += 1
                except ChannelError as exc:
                    raise ChannelError(f"normalized record {index}: {exc}") from None
                except (ValueError, OverflowError):
                    raise ChannelError(
                        f"normalized record {index} violates intake limits"
                    ) from None
    except (OSError, sqlite3.Error):
        raise ChannelError("checkpoint unavailable or not writable") from None
    return report


def run_file(
    config: ChannelConfig,
    path: Path,
    *,
    transport: httpx.BaseTransport | None = None,
) -> Report:
    with closing(read_records(path)) as records:
        return run_records(config, records, transport=transport)
