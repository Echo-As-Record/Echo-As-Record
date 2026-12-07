"""Single-writer candidate-set fence; never a substitute for registered inputs."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from uuid import UUID

from ear_contracts import SystemRecord
from ear_storage_client import PutSystemRecord, Reader

from ear_recording_attribution.payloads import DomainError


def derived_id(domain: str, anchor: str) -> str:
    """Domain-separated UUIDv7 retaining the anchor's timestamp, not UUIDv5."""
    raw = bytearray(hashlib.sha256(f"ear.attribution:{domain}:{anchor}".encode()).digest()[:16])
    raw[:6] = UUID(anchor).bytes[:6]
    raw[6] = (raw[6] & 15) | 0x70
    raw[8] = (raw[8] & 63) | 0x80
    return str(UUID(bytes=bytes(raw)))


STATE_ID = derived_id("recording_attribution:state:v1", "019a7100-0000-7000-8000-000000000000")


@dataclass
class Fence:
    current: SystemRecord | None
    next_person_number: int
    reference_revision: int
    changed: bool = False

    def allocate_person(self) -> int:
        number = self.next_person_number
        self.next_person_number += 1
        self.changed = True
        return number

    def operation(self) -> PutSystemRecord:
        payload = dict(self.current.payload) if self.current else {}
        payload.update(
            schema_version=1,
            next_person_number=self.next_person_number,
            reference_revision=self.reference_revision + int(self.changed),
        )
        return PutSystemRecord(
            "recording_attribution_state",
            STATE_ID,
            payload,
            expected_revision=self.current.revision if self.current else None,
        )


def read_fence(reader: Reader) -> Fence:
    current = reader.get_system_record(STATE_ID)
    if current is None:
        return Fence(None, 1, 0)
    p = current.payload
    if (
        current.data_type != "recording_attribution_state"
        or p.get("schema_version") != 1
        or type(p.get("next_person_number")) is not int
        or p["next_person_number"] < 1
        or type(p.get("reference_revision")) is not int
        or p["reference_revision"] < 0
    ):
        raise DomainError("invalid_attribution_state")
    return Fence(current, p["next_person_number"], p["reference_revision"])
