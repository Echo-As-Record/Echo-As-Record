"""Preprocessor-owned observation envelopes. Direct raw intake and feedback are separate."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from ear_contracts.base import DataType, Id, UtcDatetime

NonBlank = Annotated[str, Field(strict=True, pattern=r"\S")]


def _timestamp_input(value: Any) -> Any:
    if not isinstance(value, datetime | str):
        raise ValueError("timestamp requires a UTC datetime or RFC 3339 string")
    return value


Timestamp = Annotated[UtcDatetime, BeforeValidator(_timestamp_input)]


def _check_chat(kind: str, p: dict[str, Any]) -> None:
    required_ids = ["conversation_id"]
    if kind != "chat_session":
        required_ids.append("message_id")
        if not isinstance(p.get("text"), str):
            raise ValueError("chat record requires text")
    if kind == "chat_attachment":
        required_ids.append("file_id")
        if "file_ref" in p:
            from ear_contracts.records import FileRef

            FileRef.model_validate(p["file_ref"], strict=True)
    if kind == "chat_message":
        if p.get("role") not in ("user", "assistant"):
            raise ValueError("invalid chat role")
        if "parent_message_id" in p:
            required_ids.append("parent_message_id")
    if not all(isinstance(p.get(key), str) and p[key] for key in required_ids):
        raise ValueError("missing or invalid chat identifiers")
    if kind == "chat_session":
        if "title" in p and not isinstance(p["title"], str):
            raise ValueError("invalid chat title")
        if "tags" in p and not (
            isinstance(p["tags"], list) and all(isinstance(tag, str) for tag in p["tags"])
        ):
            raise ValueError("invalid chat tags")
    if "revision" in p and (type(p["revision"]) is not int or p["revision"] < 1):
        raise ValueError("invalid chat revision")
    if "content_sha256" in p and not (
        isinstance(p["content_sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", p["content_sha256"])
    ):
        raise ValueError("invalid chat digest")


class NewSequentialRecord(BaseModel):
    """Write contract; timestamps describe the observed event, not receipt time."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    id: Id
    data_type: DataType
    event_start: Timestamp
    event_end: Timestamp
    collection_channel_id: NonBlank
    preprocessor_id: NonBlank
    preprocessor_version: NonBlank
    dedup_key: NonBlank
    payload: dict[str, Any]
    display_text: NonBlank

    @model_validator(mode="after")
    def _check_record(self) -> Self:
        if self.event_end < self.event_start:
            raise ValueError("event_end precedes event_start")
        if self.data_type == "gps_geocode":
            # Geocode is shared with the existing structured payload contract.
            from ear_contracts.records import Geocode

            Geocode.model_validate(self.payload)
        elif self.data_type in {"chat_session", "chat_message", "chat_attachment"}:
            _check_chat(self.data_type, self.payload)
        return self

    def dedup_identity(self) -> tuple[str, str, str, str, str]:
        return (
            self.collection_channel_id,
            self.data_type,
            self.preprocessor_id,
            self.preprocessor_version,
            self.dedup_key,
        )


class SequentialRecord(NewSequentialRecord):
    """Persisted record. Ignore unknown future fields but reject the retired envelope."""

    model_config = ConfigDict(frozen=True, extra="allow")
    version: Literal[1]
    ingested_at: Timestamp

    @field_validator("version", mode="before")
    @classmethod
    def _version_one(cls, value: Any) -> Any:
        if type(value) is not int or value != 1:
            raise ValueError("sequential record version must be the integer 1")
        return value

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_envelope(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and ("source" in value or "adapter_version" in value):
            raise ValueError("sequential records cannot contain source or adapter_version")
        return value

    @property
    def kind(self) -> Literal["raw_record"]:
        return "raw_record"
