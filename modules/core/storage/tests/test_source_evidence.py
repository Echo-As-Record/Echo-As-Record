"""Authenticated evidence intake over real loopback HTTP and isolated PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from ear_contracts import DataChanged, DataTypeSpec, RawRecord, Registry, is_id, new_id, utcnow
from ear_contracts.source_evidence import SOURCE_EVIDENCE
from ear_storage import AuthOperator, PostgresStorage, StorageService, bootstrap, migrate
from ear_storage.core_deployment import core_identity_policies, core_mvp_registry
from ear_storage.http import create_app
from ear_storage.source_evidence import (
    BUILTIN_SOURCE_MODULES,
    SourceEvidencePolicy,
    bootstrap_source_evidence,
)
from ear_storage_client import AppendRaw, Context, PermissionDenied, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_raw, make_sequential
from fastapi.testclient import TestClient

from .test_http_postgres import live_server

PATH = "/v1/source-evidence"
POINT = "2026-11-22T01:00:00Z"
BODY = {
    "source_id": "syn:001/消息",
    "event_start": POINT,
    "event_end": POINT,
    "kind": "text",
    "text": "synthetic body",
}


def auth(principal):
    return {"Authorization": f"Bearer {principal.token}"}


def test_deployment_policy_rejects_unsafe_or_inexact_configuration():
    key = "EAR_SOURCE_EVIDENCE_PRINCIPALS"
    identity = new_id()
    assert SourceEvidencePolicy.from_env({}).allowed_principals == ()
    assert SourceEvidencePolicy.from_env({key: f"new_adapter:{identity}"}).allowed_principals == (
        ("new_adapter", identity),
    )
    for value in (
        "legacy_ear",
        "*",
        "legacy_ear:*",
        f"api:{identity}",
        f"attribution:{identity}",
        f"recording_attribution:{identity}",
        f"location_attribution:{identity}",
        f"storage:{identity}",
        f"legacy_ear:{identity},new_adapter:{identity}",
    ):
        with pytest.raises(ValueError):
            SourceEvidencePolicy.from_env({key: value})


@pytest.mark.postgres
def test_intake_acl_is_exact_and_separate_from_read_and_writes(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn)
    # Existing registered module with no source-evidence type yet.
    bootstrap(pg_dsn, Registry({}), additional_modules=("legacy_ear",))
    operator = AuthOperator(pg_dsn)
    legacy = operator.issue_principal("legacy_ear")
    api = operator.issue_principal("api", admin=True)
    other = operator.issue_principal("legacy_ear")
    policy = SourceEvidencePolicy((("legacy_ear", legacy.principal_id),))
    with TestClient(create_app(StorageService(pg_dsn, source_evidence_policy=policy))) as http:
        assert http.post(PATH, headers=auth(legacy), json=BODY).status_code == 403
        bootstrap_source_evidence(pg_dsn, ("new_adapter",))
        bootstrap_source_evidence(pg_dsn, ("new_adapter",))
        store = PostgresStorage(pg_dsn)
        assert store.registry.is_core(SOURCE_EVIDENCE)
        assert store.registry.get(SOURCE_EVIDENCE).writer == "storage"
        unrelated = operator.issue_principal("new_adapter", read_types=(SOURCE_EVIDENCE,))
        generic = operator.issue_principal("adapter", read_types=(SOURCE_EVIDENCE,))
        owner = operator.issue_principal("storage", read_types=(SOURCE_EVIDENCE,))
        assert http.post(PATH, json=BODY).status_code == 401
        with TestClient(create_app(StorageService(pg_dsn))) as disabled:
            assert disabled.post(PATH, headers=auth(legacy), json=BODY).status_code == 403
        for denied in (api, other, unrelated, generic, owner):
            assert http.post(PATH, headers=auth(denied), content=b"bad JSON").status_code == 403
        assert (
            http.post(PATH, headers=auth(legacy), json=BODY | {"channel": "librechat"}).status_code
            == 422
        )
        assert (
            http.post(PATH, headers=auth(legacy), json=BODY | {"revision": True}).status_code == 422
        )
        wrong_binding = SourceEvidencePolicy((("uploaded_recording", legacy.principal_id),))
        with TestClient(
            create_app(StorageService(pg_dsn, source_evidence_policy=wrong_binding))
        ) as wrong:
            assert wrong.post(PATH, headers=auth(legacy), json=BODY).status_code == 403
        candidate = make_raw(
            SOURCE_EVIDENCE,
            {"source_id": "spoof", "revision": 1, "kind": "text", "text": "spoof"},
            start=POINT,
        )
        with live_server(StorageService(pg_dsn, source_evidence_policy=policy)) as address:
            for issued in (legacy, generic, owner, api):
                with RemoteStorageClient(issued.token, address) as remote:
                    if issued == legacy:
                        assert SOURCE_EVIDENCE not in remote.registry
                        with pytest.raises(PermissionDenied):
                            remote.query(Query(SOURCE_EVIDENCE))
                        with pytest.raises(PermissionDenied):
                            remote.write(
                                [AppendRaw(make_sequential("transcript_segment", {}, start=POINT))],
                                Context.system(),
                            )
                    with pytest.raises(PermissionDenied):
                        remote.write([AppendRaw(candidate)], Context.system())
            with pytest.raises(PermissionDenied):
                store.client("storage").write([AppendRaw(candidate)], Context.system())
        assert (
            http.post(
                PATH,
                headers=auth(legacy) | {"X-Ear-Source-Channel": "uploaded_recording"},
                json=BODY,
            ).status_code
            == 403
        )
        assert store.query(Query(SOURCE_EVIDENCE)).items == ()
        assert http.post(PATH, headers=auth(legacy), json=BODY).status_code == 201
        operator.revoke(legacy.principal_id)
        assert http.post(PATH, headers=auth(legacy), json=BODY).status_code == 401
        replacement = operator.rotate(legacy.principal_id)
        assert http.post(PATH, headers=auth(replacement), json=BODY).status_code == 200


@pytest.mark.postgres
def test_revision_atomicity_scope_and_outbox_over_loopback(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn)
    bootstrap_source_evidence(pg_dsn, ("custom_import",))
    operator = AuthOperator(pg_dsn)
    sources = {
        module: operator.issue_principal(module)
        for module in (*BUILTIN_SOURCE_MODULES, "custom_import")
    }
    policy = SourceEvidencePolicy(tuple((m, p.principal_id) for m, p in sources.items()))
    reader = operator.issue_principal("extraction", read_types=(SOURCE_EVIDENCE,))
    store = PostgresStorage(pg_dsn)
    before_intake = utcnow()
    with live_server(StorageService(pg_dsn, source_evidence_policy=policy)) as address:

        def post(body, module="legacy_ear"):
            return httpx.post(address + PATH, json=body, headers=auth(sources[module]))

        # Concurrent conflicting first writes have exactly one winner.
        with ThreadPoolExecutor(2) as pool:
            different = BODY | {"text": "different"}
            responses = list(pool.map(post, (BODY, different)))
        assert sorted(r.status_code for r in responses) == [201, 409]
        winner = BODY if responses[0].status_code == 201 else different
        created = next(r.json() for r in responses if r.status_code == 201)
        assert is_id(created["id"]) and created["outcome"] == "written"
        seq = store.commit_seq
        replay = post(winner | {"revision": 1, "event_end": "2026-11-22T01:00:00.000Z"})
        assert replay.status_code == 200
        assert replay.json() == {"id": created["id"], "outcome": "deduplicated"}
        conflict = post(winner | {"event_end": "2026-11-22T01:02:00Z"})
        assert conflict.status_code == 409
        assert conflict.json() == {
            "code": "evidence_revision_conflict",
            "message": "source evidence revision conflicts",
            "details": {},
        }
        assert post(winner | {"kind": "context"}).status_code == 409
        assert store.commit_seq == seq
        assert len(store.outbox()) == 1
        assert (
            post(winner | {"revision": 2, "event_end": "2026-11-22T01:02:00Z"}).status_code == 409
        )
        second = post(winner | {"revision": 2})
        assert second.status_code == 201
        assert second.json()["id"] != created["id"]
        for module in ("uploaded_recording", "librechat", "custom_import"):
            assert post(winner, module).status_code == 201
        with RemoteStorageClient(reader.token, address) as remote:
            assert remote.type_revision(SOURCE_EVIDENCE) == 5
            rows = remote.query(Query(SOURCE_EVIDENCE)).items
            assert len(rows) == 5 and {r.id for r in rows} == {
                r.id for r in store.query(Query(SOURCE_EVIDENCE)).items
            }
            assert {r.source.channel for r in rows if isinstance(r, RawRecord)} == sources.keys()
            assert sorted(r.payload["revision"] for r in rows) == [1, 1, 1, 1, 2]
            for row in rows:
                assert isinstance(row, RawRecord)
                assert row.version == 1 and before_intake <= row.ingested_at <= utcnow()
                assert set(row.payload) == {"source_id", "revision", "kind", "text"}
                assert row.payload["text"] == winner["text"]
        assert all(
            isinstance(event, DataChanged)
            and event.writer == "storage"
            and event.data_type == SOURCE_EVIDENCE
            and event.root_feedback_id == "system"
            for _, events in store.outbox()
            for event in events
        )
        assert len(store.outbox()) == 5


@pytest.mark.postgres
def test_optional_registry_keeps_scheduler_working_without_implicit_grants(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn, core_mvp_registry())
    operator = AuthOperator(pg_dsn)
    expected = core_identity_policies()["dependency"]
    dep = operator.issue_principal(
        "dependency",
        read_types=expected.reads,
        subscribe_types=expected.subscriptions,
    )
    service = StorageService(pg_dsn)
    assert service.client(dep.token).scheduler_state()["coverage_complete"] is True
    bootstrap_source_evidence(pg_dsn)
    assert service.client(dep.token).scheduler_state()["coverage_complete"] is True
    assert SOURCE_EVIDENCE not in service.client(dep.token).registry


@pytest.mark.postgres
def test_allowlist_cannot_turn_a_core_writer_into_input(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn, Registry({}).extend_core(DataTypeSpec("custom_core", "raw_record", "custom")))
    bootstrap_source_evidence(pg_dsn, ("custom",))
    principal = AuthOperator(pg_dsn).issue_principal("custom")
    policy = SourceEvidencePolicy((("custom", principal.principal_id),))
    with TestClient(create_app(StorageService(pg_dsn, source_evidence_policy=policy))) as http:
        assert http.post(PATH, headers=auth(principal), json=BODY).status_code == 403
