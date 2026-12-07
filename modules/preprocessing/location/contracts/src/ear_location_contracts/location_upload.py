"""Closed input and canonical identity for the built-in manual GPS lane."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Annotated, Self
from uuid import UUID

from ear_contract_primitives.base import format_utc
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_POINTS = 128
MAX_BYTES = 65_536
CHANNEL = "location_upload"
ADAPTER_VERSION = "location-upload/1"
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _stable_id(anchor: datetime, domain: str, value: str) -> str:
    delta = anchor - _EPOCH
    ms = (delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000) % 2**48
    digest = hashlib.sha256(f"{CHANNEL}:v1:{domain}:{value}".encode("ascii")).digest()
    entropy = int.from_bytes(digest[:10], "big")
    return str(
        UUID(
            int=(ms << 80)
            | (7 << 76)
            | ((entropy & 0xFFF) << 64)
            | (2 << 62)
            | (entropy >> 12 & (2**62 - 1))
        )
    )


class _Closed(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class LocationPoint(_Closed):
    sampled_at: str
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]

    @field_validator("sampled_at")
    @classmethod
    def validate_sample_time(cls, value: str) -> str:
        if _TIMESTAMP.fullmatch(value) is None or value.endswith("-00:00"):
            raise ValueError("sampled_at requires an explicit known offset")
        try:
            datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            raise ValueError("invalid sampled_at") from None
        return value

    @property
    def at(self) -> datetime:
        return datetime.fromisoformat(self.sampled_at).astimezone(UTC)

    @property
    def key(self) -> str:
        # UTC instant and exact binary64 coordinates; timestamp spelling, ordering
        # and signed zero cannot force a second copy of the same sample.
        return json.dumps(
            [format_utc(self.at), (self.latitude or 0.0).hex(), (self.longitude or 0.0).hex()],
            separators=(",", ":"),
        )

    @property
    def id(self) -> str:
        return _stable_id(self.at, "point", self.key)

    def projection(self) -> dict[str, str | float]:
        return {
            "sampled_at": format_utc(self.at),
            "latitude": self.latitude,
            "longitude": self.longitude,
        }


class LocationUpload(_Closed):
    points: Annotated[
        tuple[LocationPoint, ...], Field(strict=False, min_length=1, max_length=MAX_POINTS)
    ]

    @model_validator(mode="after")
    def distinct_points(self) -> Self:
        if len({point.key for point in self.points}) != len(self.points):
            raise ValueError("duplicate GPS point in upload")
        return self

    @property
    def id(self) -> str:
        return _stable_id(
            min(p.at for p in self.points), "upload", ":".join(sorted(p.key for p in self.points))
        )

    def preview(self) -> dict:
        return {"point_count": len(self.points), "points": [p.projection() for p in self.points]}
