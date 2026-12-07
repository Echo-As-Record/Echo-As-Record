"""Trusted, fresh-install split writer profile; never an in-place registry update."""

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import UUID

from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec, RawRecord, Registry, SemanticRecord, is_id
from ear_storage_client import Create, PermissionDenied, PutSystemRecord, Update, WriteOp

if TYPE_CHECKING:
    from ear_storage.reader import ConnectionBoundReader

LANES = (
    ("recording_attribution", "voiceprint", "person", "person_attribution"),
    ("location_attribution", "gps_point", "place", "place_attribution"),
)


def split_specs() -> tuple[DataTypeSpec, ...]:
    specs = []
    for writer, _, kind, relation in LANES:
        specs.extend(
            (
                replace(DEFAULT_REGISTRY.get(kind), writer=writer),
                replace(
                    DEFAULT_REGISTRY.get("attribution"),
                    name=relation,
                    writer=writer,
                    description="",
                    supports_reevaluation=True,
                    requires_dependencies=True,
                ),
                DataTypeSpec(
                    writer + "_completion", "system_record", writer, reevaluation_result=True
                ),
                DataTypeSpec(writer + "_state", "system_record", writer),
                DataTypeSpec(writer + "_feedback_result", "system_record", writer),
            )
        )
    return tuple(specs)


def split_candidate(registry: Registry) -> bool:
    return any(
        spec.name in registry.core_types
        for spec in split_specs()
        if spec.name not in {"person", "place"}
    ) or any(
        registry.get(kind).writer == writer for writer, _, kind, _ in LANES if kind in registry
    )


def derived_id(domain: str, anchor: str) -> str:
    raw = bytearray(hashlib.sha256(f"ear.attribution:{domain}:{anchor}".encode()).digest()[:16])
    raw[:6] = UUID(anchor).bytes[:6]
    raw[6] = (raw[6] & 15) | 0x70
    raw[8] = (raw[8] & 63) | 0x80
    return str(UUID(bytes=bytes(raw)))


def referenced_scope(
    owner: str,
    reader: "ConnectionBoundReader",
    registry: Registry,
    ops: Sequence[WriteOp],
    read_types: frozenset[str],
) -> set[str]:
    """An authorized type writer cannot disguise a GPS point as a voice input.

    Normal type ACLs still apply. Validate immutable subjects, entity references
    and feedback routing on the storage snapshot under the same writer gate, not
    from a caller's supplied labels. Same-batch new entities are admitted.
    """
    lane = next((lane for lane in LANES if lane[0] == owner), None)
    if lane is None or not split_candidate(registry):
        return set()
    _, subject, kind, relation = lane
    if not all(
        spec.name in registry.core_types and registry.data_types.get(spec.name) == spec
        for spec in split_specs()
    ):
        raise PermissionDenied("access denied")
    expected = {}
    created = {}
    frozen = {}
    feedback = []

    def expect(identifier, dtype):
        if (
            not isinstance(identifier, str)
            or not is_id(identifier)
            or expected.setdefault(identifier, dtype) != dtype
        ):
            raise PermissionDenied("access denied")

    for op in ops:
        if isinstance(op, PutSystemRecord) and op.data_type == owner + "_feedback_result":
            identifier = op.payload.get("feedback_id")
            expect(identifier, "feedback")
            if not isinstance(identifier, str) or op.id != derived_id(
                "feedback_result:v1", identifier
            ):
                raise PermissionDenied("access denied")
            feedback.append(identifier)
        if not isinstance(op, (Create, Update)) or op.data_type not in (relation, kind):
            continue
        if isinstance(op, Create):
            created[op.id] = op.data_type
        if op.data_type == kind:
            refs = op.payload.get("references", [])
            if not isinstance(refs, (list, tuple)):
                raise PermissionDenied("access denied")
            for ref in refs:
                expect(ref, subject)
        else:
            if (
                op.payload.get("subject_type", subject) != subject
                or op.payload.get("target_type") != kind
            ):
                raise PermissionDenied("access denied")
            expect(op.payload.get("subject_id"), subject)
            expect(op.payload.get("target_id"), kind)
            if isinstance(op, Update):
                expect(op.id, relation)
                frozen[op.id] = op.payload.get("subject_id")
    if not set(expected.values()) <= read_types:
        raise PermissionDenied("access denied")
    known = reader.record_types(list(expected)) if expected else {}
    for identifier, dtype in expected.items():
        if known.get(identifier, created.get(identifier)) != dtype:
            raise PermissionDenied("access denied")
    ids = set(frozen) | set(feedback)
    records = reader.get_many(sorted(ids)) if ids else {}
    if records.keys() != ids:
        raise PermissionDenied("access denied")
    for identifier, record in records.items():
        if identifier in frozen and (
            not isinstance(record, SemanticRecord)
            or record.payload.get("subject_id") != frozen[identifier]
        ):
            raise PermissionDenied("access denied")
        if identifier in feedback and (
            not isinstance(record, RawRecord) or record.payload.get("module") != owner
        ):
            raise PermissionDenied("access denied")
    return set(expected.values())
