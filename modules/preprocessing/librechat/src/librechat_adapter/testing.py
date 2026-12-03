"""Synthetic export frames and in-memory storage shared by LibreChat tests."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterable, Sequence
from typing import Any

from ear_collect_librechat.config import EXPORT_FORMAT
from ear_storage_client import MemoryStorage
from ear_storage_client.memory import MemoryClient

from librechat_adapter.registry import with_chat_types


def line(**frame: Any) -> str:
    return json.dumps(frame, ensure_ascii=False) + "\n"


def header(version: str = "0.8.9", mode: str = "full", **extra: Any) -> str:
    return line(
        t="header",
        format=EXPORT_FORMAT,
        exporter_version="1",
        librechat_version=version,
        mode=mode,
        since=None,
        started_at="2026-11-02T00:00:00.000Z",
        account_ref="0" * 16,
        **extra,
    )


def end(watermark: str = "2026-11-01T23:58:00.000Z", **extra: Any) -> str:
    return line(t="end", complete=True, counts={}, watermark=watermark, **extra)


def conversation(cid: str = "c1", title: str = "标题", **extra: Any) -> str:
    return line(
        t="conversation",
        conversation_id=cid,
        title=title,
        created_at="2026-11-01T10:00:00.000Z",
        updated_at="2026-11-01T10:00:00.000Z",
        **extra,
    )


def message(mid: str = "m1", cid: str = "c1", text: str = "你好", **extra: Any) -> str:
    fields: dict[str, Any] = {
        "t": "message",
        "conversation_id": cid,
        "message_id": mid,
        "role": "user",
        "created_at": "2026-11-01T10:00:01.000Z",
        "updated_at": "2026-11-01T10:00:01.000Z",
        "text": text,
    }
    return line(**{**fields, **extra})


def attachment(
    file_id: str = "f1",
    *,
    mid: str = "m1",
    cid: str = "c1",
    blob_id: int | None = None,
    unavailable: str | None = None,
    media_type: str = "text/plain",
    filename: str | None = None,
    **extra: Any,
) -> str:
    fields: dict[str, Any] = {
        "t": "attachment",
        "conversation_id": cid,
        "message_id": mid,
        "message_created_at": "2026-11-01T10:00:01.000Z",
        "ref_kind": "upload",
        "file_id": file_id,
        "filename": filename if filename is not None else f"{file_id}.txt",
        "media_type": media_type,
        "blob_id": blob_id,
        "unavailable": unavailable,
    }
    return line(**{**fields, **extra})


def blob(blob_id: int, data: bytes, *, chunk: int = 1000, sha256: str | None = None) -> list[str]:
    frames = [
        line(t="blob", blob_id=blob_id, seq=i, b64=base64.b64encode(data[o : o + chunk]).decode())
        for i, o in enumerate(range(0, len(data), chunk))
    ]
    digest = sha256 or hashlib.sha256(data).hexdigest()
    return [*frames, line(t="blob_end", blob_id=blob_id, size=len(data), sha256=digest)]


def memory_storage() -> tuple[MemoryStorage, MemoryClient]:
    """带聊天类型登记的内存 ①；只在本夹具显式启用；默认登记表不变。"""
    storage = MemoryStorage(registry=with_chat_types())
    return storage, storage.client("adapter")


def join(parts: Iterable[str | Sequence[str]]) -> list[str]:
    out: list[str] = []
    for part in parts:
        out.extend([part] if isinstance(part, str) else part)
    return out
