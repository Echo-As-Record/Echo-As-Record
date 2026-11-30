"""Project explicitly selected normalized records into the generic intake contract."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any, Literal

from ear_contracts import NewRawRecord, RawRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE, EvidenceSubmission
from librechat_adapter.config import CHANNEL as CHAT_CHANNEL

from ear_adapter.config import ADAPTER_VERSION as LEGACY_VERSION
from ear_adapter.native_pipeline import NATIVE_ADAPTER_VERSION

Channel = Literal["legacy_ear", "uploaded_recording", "librechat"]
Record = RawRecord | NewRawRecord
Project = Callable[[Record], EvidenceSubmission | None]


class ChannelError(RuntimeError):
    """A fixed, safe-to-report diagnostic; never contains source input or credentials."""


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ChannelError("missing or invalid textual field")
    return value


def _revision(payload: dict[str, Any], *, default: int | None = None) -> int:
    value = payload.get("revision", default)
    if type(value) is not int or value < 1:
        raise ChannelError("invalid source revision")
    return value


def _submission(
    row: Record,
    channel: Channel,
    key: tuple[str, ...],
    revision: int,
    kind: Literal["text", "context"],
    text: str,
) -> EvidenceSubmission | None:
    if not text.strip():
        return None
    # Stable, exact provenance, not derived from text similarity, filename or ingestion time.
    # Include channel even though the receiver also namespaces by trusted writer identity.
    identity = (
        SOURCE_EVIDENCE,
        channel,
        row.source.user,
        row.source.device,
        row.source.channel,
        row.data_type,
        row.adapter_version,
        *key,
    )
    source_id = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return EvidenceSubmission(
        source_id=source_id,
        revision=revision,
        event_start=row.event_start,
        event_end=row.event_end,
        kind=kind,
        text=text,
    )


def _audio(row: Record, channel: Channel) -> EvidenceSubmission | None:
    if row.data_type == "transcript_segment":
        text = _text(row.payload, "text")
        kind = "text"
    elif row.data_type == "ambient_sound":
        label = _text(row.payload, "label")
        if not label.strip():
            return None
        text = "Detected ambient sound: " + label
        kind = "context"
    else:
        return None  # No file paths, voiceprints, GPS, or arbitrary sensor data on this wire.
    return _submission(
        row, channel, (row.dedup_key,), _revision(row.payload, default=1), kind, text
    )


def legacy_ear(row: Record) -> EvidenceSubmission | None:
    """Consume normalized raw records from the existing legacy Evidence Runner."""
    if not row.adapter_version.startswith(LEGACY_VERSION.split("/", 1)[0] + "/"):
        raise ChannelError("not a legacy Ear output")
    return _audio(row, "legacy_ear")


def uploaded_recording(row: Record) -> EvidenceSubmission | None:
    """Consume normalized raw records from the existing native recognition path."""
    if not row.adapter_version.startswith(NATIVE_ADAPTER_VERSION.split("/", 1)[0] + "/"):
        raise ChannelError("not a native recognition output")
    return _audio(row, "uploaded_recording")


def librechat(row: Record) -> EvidenceSubmission | None:
    """Consume normalized raw records from the existing LibreChat file importer."""
    if row.source.channel != CHAT_CHANNEL:
        raise ChannelError("not a LibreChat output")
    if row.data_type not in {"chat_session", "chat_message"}:
        return None  # Attachment bytes, tool output and reasoning are not evidence.
    payload = row.payload
    conversation_id = _text(payload, "conversation_id")
    revision = _revision(payload)
    if not conversation_id.strip():
        raise ChannelError("missing conversation identity")
    if row.data_type == "chat_session":
        title = _text(payload, "title")
        if not title.strip():
            return None
        return _submission(
            row,
            "librechat",
            (conversation_id,),
            revision,
            "context",
            "Conversation title (metadata): " + title,
        )

    message_id = _text(payload, "message_id")
    if not message_id.strip():
        raise ChannelError("missing message identity")
    role = payload.get("role")
    if role not in ("user", "assistant"):
        raise ChannelError("invalid chat role")
    text = _text(payload, "text")
    if not text.strip():
        return None
    if payload.get("text_truncated") is True:
        text += "\n[Source text truncated]"
    if role == "user" and not (payload.get("error") or payload.get("unfinished")):
        return _submission(row, "librechat", (conversation_id, message_id), revision, "text", text)
    prefix = (
        "Assistant response (context only): "
        if role == "assistant"
        else "Incomplete user message: "
    )
    return _submission(
        row, "librechat", (conversation_id, message_id), revision, "context", prefix + text
    )


PROJECTORS: dict[Channel, Project] = {
    "legacy_ear": legacy_ear,
    "uploaded_recording": uploaded_recording,
    "librechat": librechat,
}
