"""Authorized, closed read projections for time-stamped preprocessor outputs."""

import re
from datetime import datetime, timedelta
from typing import Any, Protocol

from ear_contracts import Registry
from ear_contracts.optional_sources import CHAT_TYPES
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import PermissionDenied, Query, TimeRange
from ear_storage_client.protocol import Reader
from ear_storage_client.queries import Page
from ear_storage_client.remote_errors import ProtocolError

from ear_sequential_records import legacy_view

CHAT = CHAT_TYPES
MAX_PAGE = 16
TEXT_LIMIT = 2000
_UTC_Z = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


class TimelineProjection(Protocol):
    """Optional effective-time translation supplied by the host."""

    def interval(self, row: SequentialRecord) -> tuple[datetime, datetime]: ...

    def page(
        self,
        reader: Reader,
        kind: str,
        time: TimeRange,
        limit: int,
        cursor: str | None,
        *,
        subject: str,
        surface: str,
    ) -> Page: ...


def window(start: str, end: str) -> TimeRange:
    if any(len(s) > 32 or not _UTC_Z.fullmatch(s) for s in (start, end)):
        raise ValueError("invalid period")
    time = TimeRange(datetime.fromisoformat(start), datetime.fromisoformat(end))
    if not timedelta(0) < time.end - time.start <= timedelta(hours=26):
        raise ValueError("invalid period")
    return time


def registered(registry: Registry, kind: str) -> bool:
    spec = registry.data_types.get(kind)
    return spec is not None and spec.kind == "raw_record" and spec.is_sequential_record


def readable_types(reader: Reader, registry: Registry, *, chat: bool) -> list[str]:
    """Registry membership is not a read grant. Probe metadata, never payloads."""
    result: list[str] = []
    for kind in sorted(registry.data_types):
        if not registered(registry, kind) or (kind in CHAT and not chat):
            continue
        try:
            reader.type_revision(kind)
        except PermissionDenied:
            continue
        result.append(kind)
    return result


def page(
    reader: Reader,
    kind: str,
    time: TimeRange,
    collection_channel_id: str | None,
    limit: int,
    cursor: str | None,
    *,
    projection: TimelineProjection | None = None,
    subject: str = "",
    legacy_source: str | None = None,
) -> dict[str, Any]:
    # A legacy category is not a channel ID. Conversely, the new filter must
    # be applied before pagination whenever canonical event time is used.
    surface = f"source-timeline/legacy/{legacy_source}" if legacy_source else "source-timeline"
    if collection_channel_id is not None:
        surface += "/channel/" + collection_channel_id
    result = (
        reader.query(
            Query(
                kind,
                time=time,
                limit=limit,
                cursor=cursor,
                collection_channel_id=collection_channel_id,
            )
        )
        if projection is None
        else projection.page(
            reader,
            kind,
            time,
            limit,
            cursor,
            subject=subject,
            surface=surface,
        )
    )
    if len(result.items) > limit or (
        result.next_cursor is not None
        and (
            not result.next_cursor or len(result.next_cursor) > 512 or result.next_cursor == cursor
        )
    ):
        raise ProtocolError("invalid_source_page")
    items: list[dict[str, Any]] = []
    audio_origins: dict[tuple[str, str], str] = {}
    for row in result.items:
        if not isinstance(row, SequentialRecord) or row.data_type != kind:
            raise ProtocolError("invalid_source_record")
        start, end = (
            (row.event_start, row.event_end) if projection is None else projection.interval(row)
        )
        if not time.overlaps(start, end):
            raise ProtocolError("invalid_source_record")
        if collection_channel_id is not None and collection_channel_id != row.collection_channel_id:
            continue
        # display_text is the producer's authorized display representation, not a
        # reason to disclose arbitrary payload fields, linked recordings or files.
        excerpt = row.display_text[:TEXT_LIMIT]
        projected: dict[str, Any] = {
            "id": row.id,
            "kind": kind,
            "collection_channel_id": row.collection_channel_id,
            "preprocessor_id": row.preprocessor_id,
            "preprocessor_version": row.preprocessor_version,
            "start": start.isoformat().replace("+00:00", "Z"),
            "end": end.isoformat().replace("+00:00", "Z"),
            "display_text": excerpt,
            "truncated": len(excerpt) != len(row.display_text),
        }
        if legacy_source is None:
            items.append(projected)
        else:
            legacy = legacy_view.item(
                reader, row, legacy_source, projected, audio_origins, TEXT_LIMIT
            )
            if legacy is not None:
                items.append(legacy)
    return {"items": items, "next_cursor": result.next_cursor}
