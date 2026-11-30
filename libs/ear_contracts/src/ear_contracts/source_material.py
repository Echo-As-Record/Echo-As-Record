"""Versioned handoff metadata; a source material is not a business record."""

import re
from datetime import UTC, datetime
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ear_contracts.base import format_utc

MAX_MATERIAL_BYTES = 512 << 20
IDENTIFIER = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
KIND = r"^[a-z][a-z0-9_]{0,47}$"
MEDIA = r"^[a-z0-9][a-z0-9.+_-]{0,63}/[a-z0-9][a-z0-9.+_-]{0,63}$"
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)


class Material(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    kind: Annotated[str, Field(pattern=KIND)]
    version: Annotated[int, Field(ge=1, le=2**31 - 1)]
    material_id: Annotated[str, Field(pattern=IDENTIFIER)]
    captured_at: str
    ended_at: str | None = None
    media_type: Annotated[str, Field(pattern=MEDIA)]
    capture_id: Annotated[str, Field(pattern=IDENTIFIER)] | None = None

    @field_validator("captured_at", "ended_at")
    @classmethod
    def known_utc(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _TIMESTAMP.fullmatch(value) or value.endswith("-00:00"):
            raise ValueError("material time requires a known UTC offset")
        try:
            return format_utc(datetime.fromisoformat(value).astimezone(UTC))
        except (OverflowError, ValueError):
            raise ValueError("invalid material time") from None

    @model_validator(mode="after")
    def bounds(self) -> Self:
        if self.ended_at is not None and datetime.fromisoformat(
            self.ended_at
        ) <= datetime.fromisoformat(self.captured_at):
            raise ValueError("invalid material interval")
        return self
