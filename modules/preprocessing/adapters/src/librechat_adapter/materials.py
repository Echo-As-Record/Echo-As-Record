"""One trusted LibreChat command's native snapshot, carried by the shared inbox."""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import tempfile
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from ear_collection.librechat.sources import CommandSource, ExportRequest, read_lines
from ear_collection.librechat.wire import (
    AttachmentFrame,
    BlobAbortFrame,
    BlobEndFrame,
    BlobFrame,
    ConversationFrame,
    EndFrame,
    ErrorFrame,
    HeaderFrame,
    MessageFrame,
    ProtocolError,
    RejectedFrame,
    parse_frame,
)
from ear_contracts.source_material import MAX_MATERIAL_BYTES, Material
from ear_materials import Delivery, Inbox, MaterialUnavailable, Policy, Receipt, Route

from librechat_adapter.engine import (
    RETRYABLE_UNAVAILABLE,
    Ingestor,
    StreamIncomplete,
)

KIND = "librechat_export"
VERSION = 1
MEDIA_TYPE = "application/x-ndjson"
_CHUNK = 256 << 10
_MAX_FRAMES = 250_000


class SnapshotTooLarge(ProtocolError):
    """The complete raw export would exceed the material limit."""

    def __init__(self, limit: int) -> None:
        super().__init__("LibreChat export exceeds material limit")
        self.limit = limit


class _Hasher(Protocol):
    def update(self, block: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


@dataclass(slots=True)
class _BlobCheck:
    seq: int = 0
    size: int = 0
    digest: _Hasher = field(default_factory=hashlib.sha256)


class _BlobReader(io.RawIOBase):
    # Inbox's SQLite blob supports bounded read(), but not readline().
    def __init__(self, stream: BinaryIO) -> None:
        super().__init__()
        self.stream = stream

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any, /) -> int:
        block = self.stream.read(len(buffer))
        buffer[: len(block)] = block
        return len(block)


def delivery_lines(stream: BinaryIO, max_line_bytes: int) -> Generator[str]:
    with io.BufferedReader(_BlobReader(stream)) as buffered:
        yield from read_lines(buffered, max_line_bytes)


class SnapshotRoute:
    def __init__(self, root: Path, archive_root: Path, device: str) -> None:
        self.root = root
        namespace = hashlib.sha256(f"{archive_root.resolve()}\0{device}".encode()).hexdigest()[:32]
        self.source = f"librechat:{device}:{namespace}"
        self.target = f"librechat_{namespace}"
        self.policy = Policy(
            [
                Route(
                    source=self.source,
                    kind=KIND,
                    versions=(VERSION,),
                    target=self.target,
                    max_bytes=MAX_MATERIAL_BYTES,
                )
            ]
        )

    def validate_delivery(self, delivery: Delivery) -> None:
        material = delivery.material
        if (
            delivery.source != self.source
            or delivery.target != self.target
            or (material.kind, material.version, material.media_type) != (KIND, VERSION, MEDIA_TYPE)
        ):
            # A foreign delivery means a routing/configuration error, not disposable input.
            raise MaterialUnavailable("unexpected LibreChat material routing")

    def capture(
        self,
        inbox: Inbox,
        source: CommandSource,
        request: ExportRequest,
        ingestor: Ingestor,
        *,
        previous_started_at: datetime | None,
        previous_watermark: datetime | None,
    ) -> Receipt:
        digest = hashlib.sha256()
        with tempfile.TemporaryFile(dir=self.root) as stage:
            with source.open_bytes(request) as raw:
                size = 0
                while chunk := raw.read(min(_CHUNK, MAX_MATERIAL_BYTES + 1 - size)):
                    size += len(chunk)
                    if size > MAX_MATERIAL_BYTES:
                        raise SnapshotTooLarge(MAX_MATERIAL_BYTES)
                    stage.write(chunk)
                    digest.update(chunk)
                stage.seek(0)
                started_at = _inspect(
                    read_lines(stage, ingestor.config.max_line_bytes),
                    ingestor,
                    request,
                    previous_started_at,
                    previous_watermark,
                )
            # A complete-looking export followed by a nonzero exit is not accepted.
            stage.seek(0)
            material = Material(
                kind=KIND,
                version=VERSION,
                material_id=digest.hexdigest(),
                media_type=MEDIA_TYPE,
                captured_at=started_at.isoformat(),
            )
            return inbox.accept(self.source, material, stage, self.policy)


def _inspect(
    lines: Iterator[str],
    ingestor: Ingestor,
    request: ExportRequest,
    previous_started_at: datetime | None,
    previous_watermark: datetime | None,
) -> datetime:
    """Check the envelope and unique business identities without converting or writing them."""
    header: HeaderFrame | None = None
    end: EndFrame | None = None
    identities: set[tuple[str, ...]] = set()
    active: dict[int, _BlobCheck] = {}
    finished: set[int] = set()
    for line_number, raw in enumerate(lines, 1):
        if line_number > _MAX_FRAMES:
            raise ProtocolError("持久导出行数超过上限")
        if not raw.strip():
            continue
        if end is not None:
            raise ProtocolError("end 帧之后仍有数据")
        frame = parse_frame(raw)
        if isinstance(frame, ErrorFrame):
            ingestor.check_export_error(frame)
        if header is None:
            if not isinstance(frame, HeaderFrame):
                raise ProtocolError("导出流必须以 header 帧开始")
            ingestor.check_export_header(frame)
            if (frame.mode, frame.since) != (request.mode, request.since):
                raise ProtocolError("导出头与请求不符")
            if previous_started_at is not None and frame.started_at <= previous_started_at:
                raise ProtocolError("导出快照不比已处理的快照更新")
            header = frame
        elif isinstance(frame, HeaderFrame):
            raise ProtocolError("导出流含重复的 header 帧")
        elif isinstance(frame, RejectedFrame):
            raise ProtocolError("持久导出含无效条目")
        elif isinstance(frame, EndFrame):
            if active:
                raise StreamIncomplete("导出含未结束的附件")
            if not frame.complete or frame.suspect_empty:
                raise StreamIncomplete("导出未完成或疑似为空")
            if frame.watermark > header.started_at or (
                previous_watermark is not None and frame.watermark < previous_watermark
            ):
                raise ProtocolError("导出水位不符合顺序")
            end = frame
        elif isinstance(frame, ConversationFrame):
            _unique(identities, (frame.conversation_id,))
        elif isinstance(frame, MessageFrame):
            _unique(identities, (frame.conversation_id, frame.message_id))
        elif isinstance(frame, AttachmentFrame):
            if (frame.blob_id is not None and frame.blob_id not in finished) or (
                frame.unavailable in RETRYABLE_UNAVAILABLE
            ):
                raise StreamIncomplete("导出含可重试的不可用附件")
            _unique(identities, (frame.conversation_id, frame.message_id, frame.file_id))
        elif isinstance(frame, BlobFrame):
            check = active.get(frame.blob_id)
            if check is None:
                check = active[frame.blob_id] = _BlobCheck()
            if frame.seq != check.seq or frame.blob_id in finished:
                raise ProtocolError("导出附件序号无效")
            try:
                block = base64.b64decode(frame.b64, validate=True)
            except (ValueError, binascii.Error):
                raise ProtocolError("导出附件不是合法的 base64") from None
            check.seq += 1
            check.size += len(block)
            if check.size > ingestor.config.max_blob_bytes:
                raise ProtocolError("导出附件超过上限")
            check.digest.update(block)
        elif isinstance(frame, BlobEndFrame):
            if frame.blob_id in finished:
                raise ProtocolError("导出附件重复结束")
            check = active.pop(frame.blob_id, None) or _BlobCheck()
            if (check.size, check.digest.hexdigest()) != (frame.size, frame.sha256):
                raise StreamIncomplete("导出附件完整性检查失败")
            finished.add(frame.blob_id)
        elif isinstance(frame, BlobAbortFrame):
            raise StreamIncomplete("导出附件字节读取中止")
    if header is None or end is None:
        raise StreamIncomplete("导出流在 end 帧之前结束")
    return header.started_at


def _unique(seen: set[tuple[str, ...]], identity: tuple[str, ...]) -> None:
    # Replaying a partially applied snapshot cannot safely alternate fingerprints of one item.
    if identity in seen:
        raise ProtocolError("持久导出含重复条目")
    seen.add(identity)
