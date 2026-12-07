"""Compatibility entry point and shared fence for the location-owned plan."""

from typing import Any

from ear_contracts import RawRecord
from ear_storage_client import Reader, WriteOp

from ear_location_attribution import payloads
from ear_location_attribution.gps_input import InvalidLocationInput
from ear_location_attribution.payloads import DomainError
from ear_location_attribution.selected_place import MAX_GPS_IDS as MAX_GPS_IDS
from ear_location_attribution.selected_place import plan_selected_place
from ear_location_attribution.state import Fence


def plan_create_place(
    reader: Reader, feedback: RawRecord, command: dict, fence: Fence
) -> tuple[list[WriteOp], dict[str, Any]]:
    try:
        ops, result = plan_selected_place(
            reader,
            feedback,
            command,
            unknown_id=fence.unknown_id,
            payloads=payloads,
            relation_type="place_attribution",
        )
    except InvalidLocationInput as exc:
        raise DomainError(str(exc)) from None
    # All candidate/reference writers share this CAS. Advancing the fence also
    # invalidates already planned automatic matches. AssertTypeRevision cannot
    # guard place/attribution here because the plan changes those types.
    fence.changed = True
    return [fence.operation(), *fence.initial_ops, *ops], result
