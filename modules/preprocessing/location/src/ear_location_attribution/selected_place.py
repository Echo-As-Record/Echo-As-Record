"""Bounded explicit GPS selection; one fenced batch, never a range job."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from ear_contracts import RawRecord, SemanticRecord, VersionRef, is_id, new_id
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import (
    Create,
    DependencyInput,
    Query,
    Reader,
    RegisterDependencies,
    Update,
    WriteOp,
    iter_query,
)

from ear_location_attribution.gps_input import LOCATION_KIND, InvalidLocationInput, coordinates

MAX_GPS_IDS = 100


class AttributionView(Protocol):
    @property
    def target_id(self) -> str: ...

    @property
    def protected(self) -> bool | None: ...


class AttributionPayloads(Protocol):
    """Shared attribution payload access, supplied by the sole writer at dispatch."""

    def raw_subject(self, reader: Reader, id: str) -> SequentialRecord: ...

    def current_attribution(self, reader: Reader, subject_id: str) -> SemanticRecord | None: ...

    def read_attribution(self, reader: Reader, record: SemanticRecord) -> AttributionView: ...

    def entity(self, reader: Reader, id: str, kind: str | None = None) -> SemanticRecord: ...

    def references(self, record: SemanticRecord) -> list[str]: ...

    def attribution_payload(
        self,
        subject: SequentialRecord,
        target_id: str,
        *,
        previous: Mapping[str, Any] | None,
        feedback_id: str,
    ) -> dict[str, Any]: ...


def plan_selected_place(
    reader: Reader,
    feedback: RawRecord,
    command: dict,
    *,
    unknown_id: str,
    payloads: AttributionPayloads,
    relation_type: str = "attribution",
) -> tuple[list[WriteOp], dict[str, Any]]:
    name, ids = command.get("name"), command.get("gps_ids")
    if not isinstance(name, str) or not name.strip() or len(name) > 256:
        raise InvalidLocationInput("invalid_name")
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= MAX_GPS_IDS
        or any(not isinstance(id, str) or not is_id(id) for id in ids)
    ):
        raise InvalidLocationInput("invalid_gps_ids")
    if len(set(ids)) != len(ids):
        raise InvalidLocationInput("duplicate_gps_ids")
    # There is no single existing object/version to guard for this multi-object command.
    # Accept ⑥'s normalized null, but never silently discard an explicit guard.
    if command.get("expected_version") is not None:
        raise InvalidLocationInput("invalid_expected_version")

    selected: list[tuple[SequentialRecord, SemanticRecord | None]] = []
    for id in ids:
        subject = payloads.raw_subject(reader, id)
        if subject.data_type != LOCATION_KIND:
            raise InvalidLocationInput("subject_type_mismatch")
        coordinates(subject)
        current = payloads.current_attribution(reader, id)
        if current is not None:
            view = payloads.read_attribution(reader, current)
            # A new place necessarily differs from the existing target. Unlike
            # correct_attribution, this command has no explicit previous-target consent.
            if view.protected is True:
                raise InvalidLocationInput("protected_attribution_conflict")
            if view.protected is None:
                raise InvalidLocationInput("legacy_protection_unknown")
            payloads.entity(reader, view.target_id, "place")
        selected.append((subject, current))

    ops: list[WriteOp] = []
    selected_ids = set(ids)
    owners: set[str] = set()
    for place in iter_query(reader, Query("place", order="id")):
        if not isinstance(place, SemanticRecord):
            raise InvalidLocationInput("invalid_candidate")
        refs = payloads.references(place)
        flag = place.payload.get("is_unknown", False)
        if type(flag) is not bool or flag != (place.id == unknown_id):
            raise InvalidLocationInput("invalid_unknown_place")
        if flag and refs:
            raise InvalidLocationInput("invalid_unknown_place")
        moving = selected_ids.intersection(refs)
        if not moving:
            continue
        if owners.intersection(moving):
            raise InvalidLocationInput("reference_owner_conflict")
        owners.update(moving)
        # Remove BEFORE creating the new reference owner (storage enforces exclusivity).
        ops.append(
            Update(
                "place",
                place.id,
                place.version,
                {**place.payload, "references": [id for id in refs if id not in selected_ids]},
                skip_history=True,
            )
        )

    target_id = new_id()
    ops.append(
        Create(
            "place",
            target_id,
            {"name": name, "references": list(ids), "is_unknown": False},
            skip_history=True,
        )
    )
    dependency = DependencyInput(
        VersionRef(data_type="place", id=target_id, version=1), ("references", "is_unknown")
    )
    attribution_ids = []
    for subject, current in selected:
        payload = payloads.attribution_payload(
            subject,
            target_id,
            previous=current.payload if current is not None else None,
            feedback_id=feedback.id,
        )
        id = current.id if current is not None else new_id()
        attribution_ids.append(id)
        if current is None:
            ops.append(Create(relation_type, id, payload))
        else:
            ops.append(Update(relation_type, id, current.version, payload))
        # Explicit selection, not automatic matching: the new target is the complete
        # mutable computation input. Do not inherit old candidate/name dependencies.
        ops.append(RegisterDependencies(relation_type, id, [dependency]))

    return ops, {
        "new_target_id": target_id,
        "subject_ids": list(ids),
        "attribution_ids": attribution_ids,
    }
