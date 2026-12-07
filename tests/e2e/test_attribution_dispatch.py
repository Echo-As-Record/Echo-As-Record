"""Both concrete writers obey the same event/transaction invariants independently."""

from dataclasses import dataclass
from typing import Any

import pytest
from ear_contracts import DataChanged, SemanticRecord, new_id
from ear_location_attribution.matching import MatchConfig as LocationConfig
from ear_location_attribution.service import AttributionService as LocationService
from ear_recording_attribution.matching import MatchConfig as RecordingConfig
from ear_recording_attribution.service import AttributionService as RecordingService
from ear_storage.core_deployment import core_mvp_registry
from ear_storage_client import (
    AppendRaw,
    ConflictError,
    Context,
    Create,
    MemoryStorage,
    Query,
    RegisterDependencies,
    Update,
)
from ear_storage_client.testing import make_sequential


@dataclass(frozen=True)
class Domain:
    owner: str
    subject: str
    entity: str
    service: Any
    config: Any
    example: dict

    @property
    def relation(self):
        return self.entity + "_attribution"


RECORDING = Domain(
    "recording_attribution",
    "voiceprint",
    "person",
    RecordingService,
    RecordingConfig(0.9),
    {"embedding": {"values": [1.0, 0.0], "shape": [2]}, "model_version": "synthetic"},
)
LOCATION = Domain(
    "location_attribution",
    "gps_point",
    "place",
    LocationService,
    LocationConfig(20),
    {"latitude": 0.0, "longitude": 0.0},
)


@pytest.fixture(params=[RECORDING, LOCATION], ids=["recording", "location"])
def lane(request):
    domain: Domain = request.param
    storage = MemoryStorage(core_mvp_registry(), duplicate_delivery=True)
    client = storage.client(domain.owner)
    raw = make_sequential(domain.subject, domain.example, start="2026-11-05T00:00:00Z")
    [event] = storage.client("adapter").write([AppendRaw(raw)], Context.system()).check().events
    assert isinstance(event, DataChanged)
    return domain, storage, client, event


def test_wrong_domain_cannot_initialize_or_consume(lane):
    domain, storage, client, event = lane
    peer = LOCATION if domain is RECORDING else RECORDING
    with pytest.raises(ValueError):
        peer.service.business(client, config=peer.config)
    other = storage.client(peer.owner)
    peer.service.business(other, config=peer.config).handle(event)
    assert not other.is_processed(peer.owner, event.event_id)
    assert not other.query(Query(peer.relation)).items


def test_failed_batch_cannot_ack_or_partially_write(lane):
    domain, _, client, event = lane

    def reject(*args):
        nonlocal attempts
        attempts += 1
        return [Create(domain.entity, identifier, {}), Create(domain.entity, identifier, {})]

    identifier, attempts = new_id(), 0
    runtime = domain.service(client, new_record=reject, feedback=reject, reevaluation=reject)
    with pytest.raises(ConflictError):
        runtime.handle(event)
    assert attempts >= 1 and client.get(identifier) is None
    assert not client.is_processed(domain.owner, event.event_id)


def test_optimistic_conflict_reloads_current_state_and_then_commits_once(lane):
    domain, _, client, event = lane
    identifier, versions = new_id(), []
    client.write([Create(domain.entity, identifier, {"counter": 0})], Context.system()).check()

    def race(reader, *_):
        row = reader.get(identifier)
        assert isinstance(row, SemanticRecord)
        versions.append(row.version)
        if len(versions) == 1:
            client.write(
                [Update(domain.entity, identifier, 1, {"counter": 10})], Context.system()
            ).check()
        return [
            Update(domain.entity, identifier, row.version, {"counter": row.payload["counter"] + 1})
        ]

    runtime = domain.service(client, new_record=race, feedback=race, reevaluation=race)
    runtime.handle(event)
    runtime.handle(event)
    assert versions == [1, 2]
    assert client.get(identifier).payload["counter"] == 11
    assert client.is_processed(domain.owner, event.event_id)


@pytest.mark.parametrize(
    ("missing", "error"),
    [("user_protected", "invalid_protection"), ("subject_type", "subject_type_mismatch")],
)
def test_incomplete_relation_never_reinterpreted_as_unprotected(lane, missing, error):
    from ear_contracts import Cause
    from ear_storage_client import PublishReevaluation

    domain, storage, client, event = lane
    runtime = domain.service.business(client, config=domain.config)
    runtime.handle(event)
    [relation] = client.query(Query(domain.relation)).items
    payload = {k: v for k, v in relation.payload.items() if k != missing}
    client.write(
        [
            Update(domain.relation, relation.id, relation.version, payload),
            RegisterDependencies(domain.relation, relation.id, []),
        ],
        Context.system(),
    ).check()
    [req] = (
        storage.client("dependency")
        .write(
            [
                PublishReevaluation(
                    domain.relation,
                    relation.id,
                    Cause(
                        data_type=domain.entity,
                        data_id=payload["target_id"],
                        old_version=None,
                        new_version=1,
                    ),
                    "synthetic",
                    event_id=new_id(),
                )
            ],
            Context.system().deeper(),
        )
        .check()
        .events
    )
    runtime.handle(req)
    outcome = client.get_reevaluation_result(req.event_id)
    assert outcome.outcome == "failed" and outcome.error_code == error
    assert client.get(relation.id).payload == payload
    assert client.is_processed(domain.owner, req.event_id)
