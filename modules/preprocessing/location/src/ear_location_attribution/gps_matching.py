"""Location-specific matching and unknown-place dependency on a read-only view."""

from ear_contracts import SemanticRecord, VersionRef
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import DependencyInput

from ear_location_attribution.gps_input import InvalidLocationInput, coordinates, distance_m


def include_candidate(item: SemanticRecord, refs: list[str], unknown_id: str) -> bool:
    flag = item.payload.get("is_unknown", False)
    if type(flag) is not bool or flag != (item.id == unknown_id):
        raise InvalidLocationInput("invalid_unknown_place")
    if flag and refs:
        raise InvalidLocationInput("unknown_place_has_references")
    return not flag


def match_gps(
    query_point: tuple[float, float],
    candidates: list[tuple[SemanticRecord, SequentialRecord]],
    gps_threshold_m: float,
) -> str | None:
    best: tuple[float, str] | None = None
    for owner, raw in candidates:
        score = distance_m(query_point, coordinates(raw))
        if score > gps_threshold_m:
            continue
        proposal = (score, owner.id)
        if best is None or proposal < best:
            best = proposal
    return best[1] if best is not None else None


def unmatched_place(unknown_id: str, *, initializing: bool) -> tuple[str, DependencyInput | None]:
    # An existing unknown place was already included by the candidate scan.
    # A just-initialized unknown place is also a final-batch dependency.
    dependency = (
        DependencyInput(
            VersionRef(data_type="place", id=unknown_id, version=1), ("references", "is_unknown")
        )
        if initializing
        else None
    )
    return unknown_id, dependency
