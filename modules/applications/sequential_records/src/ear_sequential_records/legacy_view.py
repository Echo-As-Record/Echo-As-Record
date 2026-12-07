"""Compatibility projection for installed browsers, never for old record formats."""

from typing import Any

from ear_contracts import is_id
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import PermissionDenied
from ear_storage_client.protocol import Reader

CHAT = ("chat_session", "chat_message", "chat_attachment")
RECORDINGS = ("audio_ref", "transcript_segment")
SOURCES = ("all", "legacy-ear", "librechat")


def valid_filter(kind: str, source: str) -> bool:
    if source not in SOURCES:
        return False
    return (kind in RECORDINGS and source != "librechat") or (
        kind in CHAT and source != "legacy-ear"
    )


def _audio_origin(row: SequentialRecord) -> str:
    upstream = row.payload.get("upstream")
    if row.preprocessor_id == "recording" and isinstance(upstream, dict):
        service = upstream.get("service")
        if service == "ear":
            return "legacy-ear"
        if service == "ear-native":
            return "native-ear"
    return "other"


def item(
    reader: Reader,
    row: SequentialRecord,
    source: str,
    projected: dict[str, Any],
    audio_origins: dict[tuple[str, str], str],
    text_limit: int,
) -> dict[str, Any] | None:
    kind = row.data_type
    origin = "other"
    if kind == "audio_ref":
        origin = _audio_origin(row)
    elif kind == "transcript_segment":
        audio_id = row.payload.get("audio_ref_id")
        if row.preprocessor_id == "recording" and isinstance(audio_id, str) and is_id(audio_id):
            key = (row.collection_channel_id, audio_id)
            if key not in audio_origins:
                try:
                    audio = reader.get(audio_id)
                except PermissionDenied:
                    audio = None
                audio_origins[key] = (
                    _audio_origin(audio)
                    if isinstance(audio, SequentialRecord)
                    and audio.id == audio_id
                    and audio.data_type == "audio_ref"
                    and audio.collection_channel_id == row.collection_channel_id
                    else "other"
                )
            origin = audio_origins[key]
    elif kind in CHAT:
        # The installed browser can represent only LibreChat chat streams. Never
        # label a plugin's chat as LibreChat on the strength of its type alone.
        if (
            row.preprocessor_id != "librechat-chat"
            or row.payload.get("source_system") != "librechat"
        ):
            return None
        origin = "librechat"
    if source != "all" and source != origin:
        return None
    title = row.payload.get("title" if kind == "chat_session" else "filename")
    text = row.payload.get("text") if kind in ("transcript_segment", "chat_message") else None
    role = row.payload.get("role")
    return {
        "id": projected["id"],
        "kind": kind,
        "start": projected["start"],
        "end": projected["end"],
        "source": origin,
        "title": title[:240]
        if isinstance(title, str) and kind in ("chat_session", "chat_attachment")
        else "",
        "text": text[:text_limit] if isinstance(text, str) else "",
        "truncated": isinstance(text, str)
        and (len(text) > text_limit or row.payload.get("text_truncated") is True),
        "role": role if kind == "chat_message" and role in ("user", "assistant") else None,
    }
