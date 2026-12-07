"""Isolated authenticated HTTP/PostgreSQL/NATS attribution; synthetic inputs only.

Explicit fixture registry, no migration of existing deployments. Real broker for
new input/Finish; fault tests discard batch responses on the real HTTP boundary.
Worker and private journal reopen in-process, not an OS crash or full deployment.
"""

import asyncio
from contextlib import ExitStack, suppress
from functools import partial

import pytest
from ear_adapter import AdapterConfig, AlreadyIngested, Ingested, Runner
from ear_adapter.testing import FakeLocator, FakeSource, evidence_json
from ear_contracts import (
    Cause,
    ReevaluationRequested,
    SemanticRecord,
    new_id,
)
from ear_contracts.sequential import SequentialRecord
from ear_location_attribution.matching import MatchConfig as LocationConfig
from ear_location_attribution.service import AttributionService as LocationWriter
from ear_recording_attribution.feedback import feedback_result_id
from ear_recording_attribution.matching import MatchConfig as RecordingConfig
from ear_recording_attribution.service import AttributionService as RecordingWriter
from ear_storage import migrate
from ear_storage.auth import AuthOperator
from ear_storage.core_deployment import bootstrap_core, core_identity_policies
from ear_storage.http import create_app
from ear_storage.relay import RelayConfig, RelayStore, run_relay
from ear_storage.service import StorageService
from ear_storage_client import AppendRaw, Context, PermissionDenied, PublishReevaluation, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import CommitUnknown
from ear_storage_client.testing import make_raw, make_sequential
from ear_storage_client.worker_transactions import CommitJournal
from nats.js.errors import NotFoundError
from starlette.responses import Response

from .test_api_gateway_integration import Harness, loopback
from .test_relay import reader

pytestmark = [pytest.mark.postgres, pytest.mark.nats]
RECORDING = "recording_attribution"
LOCATION = "location_attribution"
LOCATION_CONFIG = LocationConfig(gps_threshold_m=100)
RECORDING_CONFIG = RecordingConfig(
    cosine_threshold=0.9,
    unnamed_margin=0.0,
    named_threshold=0.9,
    named_margin=0.0,
    aggregation="max",
    top_k=None,
    safe_anonymous_reuse=True,
)
RAW_TYPES = {
    "audio_ref",
    "transcript_segment",
    "local_speaker",
    "voiceprint",
    "ambient_sound",
    "gps_point",
    "phone_info",
}


@pytest.fixture
def attribution_runtime(pg_dsn, nats_server, tmp_path):
    migrate(pg_dsn)
    bootstrap_core(pg_dsn)
    suffix = new_id().replace("-", "")
    cfg = RelayConfig(
        servers=(nats_server.url,),
        token=nats_server.token,
        stream="EAR_IT_" + suffix,
        prefix="ear_it_" + suffix,
        timeout=2,
        max_bytes=1024 * 1024,
        max_msgs=1000,
    )
    operator = AuthOperator(pg_dsn)
    policies = core_identity_policies()

    def issue(owner):
        policy = policies[owner]
        return operator.issue_principal(
            policy.module, read_types=policy.reads, subscribe_types=policy.subscriptions
        )

    principals = {owner: issue(owner) for owner in (RECORDING, LOCATION)}
    for owner, principal in principals.items():
        operator.reserve_consumer_identity(owner, principal.principal_id)
    adapter = operator.issue_principal("adapter", read_types=RAW_TYPES)
    api = issue("api_user")
    dependency = issue("dependency")
    peer = issue(RECORDING)
    app = create_app(StorageService(pg_dsn, relay_config=cfg))
    fault = Harness(owner=RECORDING, armed=False, committed=False, bodies=[])

    @app.middleware("http")
    async def lose_commit(request, call_next):
        body = await request.json() if request.url.path == "/v1/batches" else None
        match = body is not None and any(
            op["op"] == "MarkProcessed" and op["body"]["consumer"] == fault.owner
            for op in body["ops"]
        )
        if match:
            fault.bodies.append(body)
        lose = match and fault.armed
        if lose:
            fault.armed = False
            if not fault.committed:
                return Response("synthetic unavailable", status_code=503)
        response = await call_next(request)
        if lose:
            assert response.status_code == 200
            return Response("synthetic dropped receipt", status_code=200)
        return response

    try:
        with ExitStack() as stack:
            url = stack.enter_context(loopback(app))
            clients = {
                name: stack.enter_context(RemoteStorageClient(p.token, url))
                for name, p in (
                    *principals.items(),
                    ("adapter", adapter),
                    ("api", api),
                    ("dependency", dependency),
                    ("peer", peer),
                )
            }
            yield Harness(
                clients=clients,
                operator=operator,
                peer=peer,
                dsn=pg_dsn,
                cfg=cfg,
                fault=fault,
                stack=stack,
                directory=tmp_path,
                principals=principals,
                url=url,
            )
    finally:

        async def cleanup():
            async with reader(cfg) as js:
                with suppress(NotFoundError):
                    await js.delete_stream(cfg.stream)

        asyncio.run(cleanup())


def relay(rt):
    return asyncio.run(run_relay(RelayStore(rt.dsn, rt.cfg), once=True))


def worker(rt, owner=RECORDING):
    journal = CommitJournal(rt.directory / owner, namespace="synthetic-" + owner)
    if owner == RECORDING:
        service = RecordingWriter.business(
            rt.clients[owner], config=RECORDING_CONFIG, journal=journal
        )
    elif owner == LOCATION:
        service = LocationWriter.business(
            rt.clients[owner], config=LOCATION_CONFIG, journal=journal
        )
    else:
        raise ValueError(owner)
    return service, journal


@pytest.mark.parametrize("profile", [False, True])
def test_import_feedback_and_finish_through_broker(attribution_runtime, profile, monkeypatch):
    rt = attribution_runtime
    if profile:
        for owner in (RECORDING, LOCATION):
            client = rt.clients[owner]
            monkeypatch.setattr(client, "snapshot", partial(client.snapshot, profile=owner))
    service, journal = worker(rt)
    try:
        service.subscribe()
        location, location_journal = worker(rt, LOCATION)
        rt.stack.callback(location_journal.close)
        location.subscribe()
        source = FakeSource({"cap-1": evidence_json()})

        def importer():
            return Runner(
                source=source,
                storage=rt.clients["adapter"],
                locator=FakeLocator(),
                config=AdapterConfig(collection_channel_id="test-legacy-ear"),
            )

        assert isinstance(importer().run_once(capture_ids=["cap-1"]).outcomes[0], Ingested)
        assert relay(rt).delivered > 0
        rt.clients[RECORDING].run_until_idle()
        attrs = rt.clients[RECORDING].query(Query("person_attribution")).items
        rt.clients[LOCATION].run_until_idle()
        assert len(attrs) == 2 and all(row.writer == RECORDING for row in attrs)
        (place_attr,) = rt.clients[LOCATION].query(Query("place_attribution")).items
        assert place_attr.writer == LOCATION
        assert rt.clients[RECORDING].get(place_attr.id) is None
        assert rt.clients[LOCATION].get(attrs[0].id) is None
        assert rt.clients[RECORDING].count(Query("person")) == 1
        assert rt.clients[LOCATION].count(Query("place")) == 1
        assert isinstance(importer().run_once(capture_ids=["cap-1"]).outcomes[0], AlreadyIngested)
        current = next(a for a in attrs if a.payload["target_type"] == "person")
        source_voice = rt.clients[RECORDING].get(current.payload["subject_id"])
        assert isinstance(source_voice, SequentialRecord)
        speaker_id = source_voice.payload["local_speaker_id"]
        assert rt.clients["adapter"].get(speaker_id) is not None
        assert rt.clients[RECORDING].get(speaker_id) is None  # hidden by the read policy
        # A second, non-reference match under the real worker's read scope. In
        # particular the attribution-profile snapshot need not allow speaker reads.
        probe = make_sequential("voiceprint", source_voice.payload, start="2026-11-05T09:00:00Z")
        rt.clients["adapter"].write([AppendRaw(probe)], Context.system()).check()
        relay(rt)
        rt.clients[RECORDING].run_until_idle()
        probe_matches = (
            rt.clients[RECORDING]
            .query(Query("person_attribution", where={"subject_id": probe.id}))
            .items
        )
        assert len(probe_matches) == 1
        assert probe_matches[0].payload["target_id"] == current.payload["target_id"]
        probe_deps = rt.clients[RECORDING].dependencies_of(probe_matches[0].id)
        assert [(d.depends_on.id, d.fields) for d in probe_deps] == [
            (current.payload["target_id"], ("name", "references")),
        ]
        feedback = make_raw(
            "feedback",
            {
                "module": RECORDING,
                "command": {
                    "kind": "confirm_attribution",
                    "subject_id": current.payload["subject_id"],
                    "target_id": current.payload["target_id"],
                },
            },
            start="2026-11-05T09:00:00Z",
        )
        rt.clients["api"].write([AppendRaw(feedback)], Context.feedback(feedback.id)).check()
        relay(rt)
        rt.clients[RECORDING].run_until_idle()
        receipt = rt.clients["api"].get_system_record(feedback_result_id(feedback.id))
        assert receipt is not None and receipt.payload["status"] == "succeeded"
        protected = rt.clients[RECORDING].get(current.id)
        assert isinstance(protected, SemanticRecord) and protected.payload["user_protected"]
        target = rt.clients[RECORDING].get(protected.payload["target_id"])
        assert target is not None
        event = (
            rt.clients["dependency"]
            .write(
                [
                    PublishReevaluation(
                        "person_attribution",
                        protected.id,
                        Cause(
                            data_type="person",
                            data_id=target.id,
                            old_version=None,
                            new_version=target.version,
                        ),
                        "synthetic protected recheck",
                    ),
                ],
                Context.feedback(feedback.id).deeper(),
            )
            .check()
            .events[0]
        )
        assert isinstance(event, ReevaluationRequested)
        relay(rt)
        rt.clients[RECORDING].run_until_idle()
        result = rt.clients["dependency"].get_reevaluation_result(event.event_id)
        assert result is not None and result.outcome == "unchanged"
        assert result.root_feedback_id == feedback.id and result.depth == event.depth
        assert rt.clients[RECORDING].get(protected.id) == protected
        assert rt.clients[RECORDING].is_processed(RECORDING, event.event_id)
        deps = rt.clients[RECORDING].dependencies_of(protected.id)
        assert deps
        stale = rt.clients[RECORDING].stale_dependencies([d.depends_on.id for d in deps])
        assert not any(d.dependent.id == protected.id for d in stale)
        service.handle(event)
        assert rt.clients["dependency"].get_reevaluation_result(event.event_id) == result
        assert not rt.clients[RECORDING].deadletters(RECORDING)
        with pytest.raises(PermissionDenied):
            rt.clients["peer"].subscribe(RECORDING, lambda _: None)
    finally:
        journal.close()


@pytest.mark.parametrize("committed", [False, True])
def test_identical_commit_replay_after_journal_reopen(attribution_runtime, committed):
    rt = attribution_runtime
    voice = make_sequential(
        "voiceprint",
        {
            "embedding": {"values": [1.0, 0.0], "shape": [2], "dtype": "float32"},
            "model_version": "synthetic/v1",
        },
        start="2026-11-05T09:00:00Z",
    )
    event = rt.clients["adapter"].write([AppendRaw(voice)], Context.system()).check().events[0]
    service, journal = worker(rt)
    rt.fault.committed, rt.fault.armed = committed, True
    try:
        with pytest.raises(CommitUnknown):
            service.handle(event)
        assert journal.pending(event.event_id) is not None
    finally:
        journal.close()
    service, journal = worker(rt)
    try:
        service.handle(event)
        assert journal.pending(event.event_id) is None
        assert len(rt.fault.bodies) == 2
        assert rt.fault.bodies[0] == rt.fault.bodies[1]  # request_id, ops and context identical
        assert rt.clients[RECORDING].count(Query("person_attribution")) == 1
        assert rt.clients[RECORDING].count(Query("person")) == 1
        assert rt.clients[LOCATION].count(Query("place")) == 0
        service.handle(event)
        assert len(rt.fault.bodies) == 2
    finally:
        journal.close()


@pytest.mark.parametrize("committed", [False, True])
def test_subscription_restart_resolves_pending_without_handler_redelivery(
    attribution_runtime, committed
):
    rt = attribution_runtime
    service, journal = worker(rt)
    service.subscribe()
    voice = make_sequential(
        "voiceprint",
        {
            "embedding": {"values": [1.0, 0.0], "shape": [2], "dtype": "float32"},
            "model_version": "synthetic/v1",
        },
        start="2026-11-05T09:00:00Z",
    )
    event = rt.clients["adapter"].write([AppendRaw(voice)], Context.system()).check().events[0]
    relay(rt)
    rt.fault.committed, rt.fault.armed = committed, True
    try:
        # The SDK NACKs handler exceptions; committed markers suppress later callbacks.
        assert rt.clients[RECORDING].poll_once(RECORDING) == 1
        assert journal.pending(event.event_id) is not None
    finally:
        journal.close()
    rt.clients[RECORDING] = RemoteStorageClient(rt.principals[RECORDING].token, rt.url)
    service, journal = worker(rt)
    try:
        service.subscribe()
        # Startup must replay pending receipts independently of broker delivery.
        assert journal.pending(event.event_id) is None
        assert len(rt.fault.bodies) == 2
        assert rt.fault.bodies[0] == rt.fault.bodies[1]
        assert rt.clients[RECORDING].is_processed(RECORDING, event.event_id)
        assert rt.clients[RECORDING].count(Query("person_attribution")) == 1
        assert rt.clients[RECORDING].count(Query("person")) == 1
        rt.clients[RECORDING].run_until_idle()
        assert len(rt.fault.bodies) == 2
    finally:
        journal.close()
        rt.clients[RECORDING].close()
