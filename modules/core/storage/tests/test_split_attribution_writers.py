"""Real planners and storage validation with synthetic account data only."""

from pathlib import Path

import pytest
from ear_contracts import Cause, SemanticRecord, new_id
from ear_location_attribution.matching import MatchConfig as LocationConfig
from ear_location_attribution.service import AttributionService as LocationWriter
from ear_recording_attribution.matching import MatchConfig as RecordingConfig
from ear_recording_attribution.service import AttributionService as RecordingWriter
from ear_storage.core_deployment import core_identity_policies, core_mvp_registry
from ear_storage_client import (
    AppendRaw,
    Context,
    Create,
    MemoryStorage,
    PermissionDenied,
    PublishReevaluation,
    Query,
)
from ear_storage_client.testing import make_raw, make_sequential
from ear_storage_client.worker_transactions import CommitJournal


def test_two_writers_separate_scopes_atomic_feedback_and_rejudgment():
    registry = core_mvp_registry()
    policies = core_identity_policies()
    assert "attribution" not in policies
    assert not (
        {"place", "gps_point", "place_attribution"} & policies["recording_attribution"].reads
    )
    assert not (
        {"person", "voiceprint", "person_attribution"} & policies["location_attribution"].reads
    )
    storage = MemoryStorage(registry=registry)
    voice = storage.client("recording_attribution")
    gps = storage.client("location_attribution")
    rv = RecordingWriter.business(voice, config=RecordingConfig(0.9))
    lv = LocationWriter.business(gps, config=LocationConfig(100))
    for client, foreign in ((voice, "place"), (gps, "person")):
        with pytest.raises(PermissionDenied):
            client.write([Create(foreign, new_id(), {"name": "invalid"})], Context.system()).check()
    for kind, payload, relation, owner, service, other in (
        (
            "voiceprint",
            {"embedding": {"values": [1.0, 0.0], "shape": [2]}, "model_version": "synthetic"},
            "person_attribution",
            voice,
            rv,
            lv,
        ),
        ("gps_point", {"latitude": 0.0, "longitude": 0.0}, "place_attribution", gps, lv, rv),
    ):
        raw = make_sequential(kind, payload, start="2026-11-05T00:00:00Z")
        event = (
            storage.client("adapter").write([AppendRaw(raw)], Context.system()).check().events[0]
        )
        other.handle(event)
        service.handle(event)
        service.handle(event)
        rows = owner.query(Query(relation, where={"subject_id": raw.id})).items
        assert len(rows) == 1
        row = rows[0]
        if kind == "gps_point":
            cmd = {"kind": "create_place", "gps_ids": [raw.id], "name": "synthetic"}
        else:
            cmd = {
                "kind": "confirm_attribution",
                "subject_id": raw.id,
                "target_id": row.payload["target_id"],
            }
        fb = make_raw(
            "feedback", {"module": owner.module, "command": cmd}, start="2026-11-05T00:00:00Z"
        )
        event = storage.client("api").write([AppendRaw(fb)], Context.system()).check().events[0]
        other.handle(event)
        service.handle(event)
        now = owner.get(row.id)
        assert isinstance(now, SemanticRecord)
        assert now.payload["user_protected"] is True
        target = owner.get(now.payload["target_id"])
        assert isinstance(target, SemanticRecord)
        rejudge = (
            storage.client("dependency")
            .write(
                [
                    PublishReevaluation(
                        relation,
                        row.id,
                        Cause(
                            data_type=target.data_type,
                            data_id=target.id,
                            old_version=None,
                            new_version=target.version,
                        ),
                        "synthetic",
                    )
                ],
                Context.system().deeper(),
            )
            .check()
            .events[0]
        )
        service.handle(rejudge)
        final = owner.get(row.id)
        assert isinstance(final, SemanticRecord) and final.payload == now.payload


def test_standby_journal_check_never_creates_or_discards(tmp_path: Path):
    path = tmp_path / "recording"
    with (
        pytest.raises(FileNotFoundError),
        CommitJournal.hold_drained(path, namespace="account:test"),
    ):
        pass
    assert not path.exists()
    journal = CommitJournal(path, namespace="account:test")
    event = new_id()
    intent = journal.prepare(event, [], Context.system())
    journal.close()
    with pytest.raises(ValueError), CommitJournal.hold_drained(path, namespace="account:test"):
        pass
    journal = CommitJournal(path, namespace="account:test")
    assert journal.pending(event) == intent
    journal.complete(event)
    journal.close()
    with pytest.raises(ValueError), CommitJournal.hold_drained(path, namespace="another"):
        pass
    with CommitJournal.hold_drained(path, namespace="account:test"), pytest.raises(BlockingIOError):
        CommitJournal(path, namespace="account:test")


@pytest.mark.postgres
def test_postgres_split_bootstrap_and_fenced_legacy(pg_dsn, tmp_path):
    import json

    from ear_storage import migrate
    from ear_storage.auth import AuthOperator
    from ear_storage.core_deployment import (
        bootstrap_core,
        init_core_identities,
    )
    from ear_storage.http import create_app
    from ear_storage.service import StorageService
    from ear_storage_client import InvalidRequest
    from ear_storage_client.remote import RemoteStorageClient

    from .test_api_gateway_integration import loopback

    migrate(pg_dsn)
    assert bootstrap_core(pg_dsn)
    assert not bootstrap_core(pg_dsn)
    with pytest.raises(InvalidRequest):
        AuthOperator(pg_dsn).issue_principal("attribution")
    output = tmp_path / "private" / "credentials.json"
    assert init_core_identities(pg_dsn, output)
    creds = json.loads(output.read_text())["credentials"]
    assert "attribution" not in creds
    with loopback(create_app(StorageService(pg_dsn))) as url:
        for owner, foreign in [
            ("recording_attribution", "place"),
            ("location_attribution", "person"),
        ]:
            with (
                RemoteStorageClient(creds[owner]["token"], url) as client,
                pytest.raises(PermissionDenied),
            ):
                client.write([Create(foreign, new_id(), {})], Context.system()).check()

        with (
            RemoteStorageClient(creds["adapter"]["token"], url) as adapter,
            RemoteStorageClient(creds["recording_attribution"]["token"], url) as recording,
        ):
            point = make_sequential(
                "gps_point", {"latitude": 0.0, "longitude": 0.0}, start="2026-11-05T00:00:00Z"
            )
            adapter.write([AppendRaw(point)], Context.system()).check()
            # Cannot evade the domain ACL by labelling a GPS point as a voice reference.
            with pytest.raises(PermissionDenied):
                recording.write(
                    [Create("person", new_id(), {"references": [point.id]})], Context.system()
                ).check()

            voice = make_sequential("voiceprint", {}, start="2026-11-05T00:00:00Z")
            adapter.write([AppendRaw(voice)], Context.system()).check()
            target = new_id()
            recording.write([Create("person", target, {})], Context.system()).check()
            payload = {
                "subject_type": "voiceprint",
                "subject_id": voice.id,
                "target_type": "person",
                "target_id": target,
                "user_protected": False,
            }
            for invalid in (
                {k: v for k, v in payload.items() if k != "subject_type"},
                {k: v for k, v in payload.items() if k != "user_protected"},
                {**payload, "user_protected": 1},
            ):
                with pytest.raises(PermissionDenied):
                    recording.write(
                        [Create("person_attribution", new_id(), invalid)], Context.system()
                    )


def test_worker_rejects_mutated_entity_registration():
    from dataclasses import replace

    from ear_contracts import Registry

    registry = core_mvp_registry()
    specs = dict(registry.data_types)
    specs["place"] = replace(specs["place"], writer="recording_attribution")
    client = MemoryStorage(
        registry=Registry(specs, registry.event_publishers, registry.core_types)
    ).client("location_attribution")
    with pytest.raises(ValueError, match="domain-owned"):
        LocationWriter.business(client, config=LocationConfig(100))


@pytest.mark.postgres
def test_postgres_existing_profile_never_auto_upgrades(pg_dsn):
    from ear_contracts import DataTypeSpec, Registry
    from ear_storage import bootstrap, migrate
    from ear_storage.core_deployment import CoreDeploymentError, bootstrap_core
    from ear_storage.service import _attribution_mode

    # This represents an unsupported persisted database, never an initialization option.
    old = Registry({}).extend_core(DataTypeSpec("person", "semantic", "attribution"))
    migrate(pg_dsn)
    bootstrap(pg_dsn, old)
    assert _attribution_mode(old) == "unavailable"
    with pytest.raises(CoreDeploymentError):
        bootstrap_core(pg_dsn)
