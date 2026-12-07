"""Bound the reference reads without changing matching decisions or dependencies."""

import math
from dataclasses import replace
from unittest.mock import Mock

import pytest
from ear_contracts import SemanticRecord, new_id
from ear_contracts.sequential import SequentialRecord
from ear_location_attribution.matching import MatchConfig, distance_m, match
from ear_location_attribution.payloads import DomainError
from ear_storage_client import Context, Create, Page, Reader

from .attribution_support import CONFIG, append, setup


def test_gps_threshold_tie_and_explicit_reference_are_exact():
    threshold = distance_m((0.0, 0.0), (0.0, 1.0))
    assert threshold == pytest.approx(111195.0802335329, rel=0, abs=1e-8)
    config = MatchConfig(threshold)
    below = replace(config, gps_threshold_m=math.nextafter(threshold, 0.0))
    storage, client, _service = setup()
    subject_id = append(storage, "gps_point").data_id
    refs = [
        append(storage, "gps_point", {"latitude": 0.0, "longitude": 1.0}).data_id for _ in range(2)
    ]
    first, second, empty, unknown = sorted(new_id() for _ in range(4))
    client.write(
        [
            Create("place", second, {"references": [refs[1]]}),
            Create("place", first, {"references": [refs[0]]}),
            Create("place", empty, {"references": []}),
            Create("place", unknown, {"references": [], "is_unknown": True}),
        ],
        Context.system(),
    ).check()
    with client.snapshot() as snap:
        subject = snap.get(subject_id)
        explicit = snap.get(refs[1])
        assert isinstance(subject, SequentialRecord) and isinstance(explicit, SequentialRecord)
        tied = match(snap, subject, config, unknown)
        out_of_range = match(snap, subject, below, unknown)
        direct = match(snap, explicit, config, unknown)
    assert [tied.target_id, out_of_range.target_id, direct.target_id] == [first, None, second]
    assert tied.dependencies == out_of_range.dependencies == direct.dependencies
    assert [d.id for d in tied.dependencies] == [first, second, empty, unknown]
    assert all(d.fields == ("is_unknown", "references") for d in tied.dependencies)


@pytest.mark.parametrize("missing_reference", [False, True])
def test_gps_candidate_policy_preserves_reference_error_order(missing_reference):
    storage, client, _service = setup()
    ref = append(storage, "gps_point").data_id
    subject_id = append(storage, "gps_point").data_id
    place, unknown = sorted((new_id(), new_id()))
    client.write([Create("place", place, {"references": [ref]})], Context.system()).check()
    with client.snapshot() as snap:
        owner, subject = snap.get(place), snap.get(subject_id)
        assert isinstance(owner, SemanticRecord) and isinstance(subject, SequentialRecord)
        first = owner.model_copy(
            update={"payload": {"references": [new_id() if missing_reference else ref]}}
        )
        invalid_unknown = owner.model_copy(
            update={"id": unknown, "payload": {"references": [subject_id], "is_unknown": True}}
        )
        reader = Mock(spec=Reader, wraps=snap)
        reader.query.return_value = Page((first, invalid_unknown), None)
        code = "invalid_subject" if missing_reference else "unknown_place_has_references"
        with pytest.raises(DomainError, match=f"^{code}$"):
            match(reader, subject, CONFIG, unknown)
        reader.get_many.assert_called_once_with(first.payload["references"])
