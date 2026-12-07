import pytest
from ear_contracts import new_id
from ear_location_attribution.matching import distance_m
from ear_location_attribution.payloads import DomainError
from ear_location_attribution.service import AttributionService
from ear_location_attribution.state import STATE_ID
from ear_storage_client import (
    Context,
    Create,
    Query,
)

from .attribution_support import CONFIG, append, attr, present, setup


def test_gps_unknown_singleton_restart_and_distance():
    storage, client, service = setup()
    first, second = append(storage, "gps_point"), append(storage, "gps_point")
    service.handle(first)
    AttributionService.business(client, config=CONFIG).handle(second)
    target = attr(client, first).payload["target_id"]
    assert attr(client, second).payload["target_id"] == target
    assert client.count(Query("place")) == 1
    assert all(
        d.fields == ("is_unknown", "references")
        for d in client.dependencies_of(attr(client, first).id)
    )
    assert present(client.get(target)).payload == {
        "name": None,
        "references": [],
        "is_unknown": True,
    }
    # Synthetic existing user-created place. Real create_place feedback is out of this slice.
    place = new_id()
    state = present(client.get_system_record(STATE_ID))
    from ear_storage_client import PutSystemRecord

    client.write(
        [
            Create("place", place, {"name": "Synthetic", "references": [first.data_id]}),
            PutSystemRecord(
                "location_attribution_state",
                STATE_ID,
                {**state.payload, "reference_revision": state.payload["reference_revision"] + 1},
                expected_revision=state.revision,
            ),
        ],
        Context.system(),
    ).check()
    near = append(storage, "gps_point", {"latitude": 0.0001, "longitude": 0.0})
    service.handle(near)
    assert attr(client, near).payload["target_id"] == place
    far = append(storage, "gps_point", {"latitude": 1.0, "longitude": 0.0})
    service.handle(far)
    assert attr(client, far).payload["target_id"] == target
    assert distance_m((0, 179.9999), (0, -179.9999)) < 30


@pytest.mark.parametrize(
    "payload",
    [
        {"latitude": 91, "longitude": 0},
        {"latitude": False, "longitude": 0},
        {"latitude": 0, "longitude": 181},
    ],
)
def test_invalid_gps_does_not_create_unknown(payload):
    storage, client, service = setup()
    event = append(storage, "gps_point", payload)
    with pytest.raises(DomainError):
        service.handle(event)
    assert client.count(Query("place")) == 0
