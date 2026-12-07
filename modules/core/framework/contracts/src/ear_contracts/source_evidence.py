"""Source evidence input and stored raw-record payload."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictStr,
    field_validator,
    model_validator,
)

from ear_contracts.base import UtcDatetime

SOURCE_EVIDENCE: Final = "source_evidence"

_UTC_WIRE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


def _utc_input(value: object) -> object:
    if isinstance(value, datetime) or (isinstance(value, str) and _UTC_WIRE.fullmatch(value)):
        return value
    raise ValueError("expected a UTC datetime or an RFC 3339 UTC string (microsecond precision)")


EvidenceTime = Annotated[UtcDatetime, BeforeValidator(_utc_input)]
EvidenceRevision = Annotated[int, Field(strict=True, ge=1)]


class SourceEvidencePayload(BaseModel):
    """Content in a stored raw record; revision is distinct from RawRecord.version."""

    model_config = ConfigDict(frozen=True, extra="allow")
    source_id: Annotated[StrictStr, Field(min_length=1, max_length=512)]
    revision: EvidenceRevision
    kind: Literal["text", "context"]
    text: Annotated[StrictStr, Field(min_length=1, max_length=64_000)]

    @field_validator("source_id", "text")
    @classmethod
    def _storage_text(cls, value: str) -> str:
        if "\x00" in value or not value.strip():
            raise ValueError("evidence strings must be nonblank and cannot contain NUL")
        value.encode("utf-8")
        return value


class EvidenceSubmission(SourceEvidencePayload):
    """Closed intake body. Storage binds the channel from the authenticated identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    revision: EvidenceRevision = 1
    event_start: EvidenceTime
    event_end: EvidenceTime

    @model_validator(mode="after")
    def _time_order(self) -> Self:
        if self.event_end < self.event_start:
            raise ValueError("event_end precedes event_start")
        return self

    def payload(self) -> SourceEvidencePayload:
        return SourceEvidencePayload(
            source_id=self.source_id, revision=self.revision, kind=self.kind, text=self.text
        )
