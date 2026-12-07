"""Isolated database tests of the fixed GPS-only Storage capability."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress

import pytest
from ear_api.app import create_app as api_app
from ear_api.config import Settings
from ear_contracts import DataChanged, new_id
from ear_contracts.location_upload import CHANNEL, LocationPoint, LocationUpload
from ear_contracts.sequential import SequentialRecord
from ear_location_attribution.matching import MatchConfig
from ear_location_attribution.service import AttributionService
from ear_storage import AuthOperator, PostgresStorage, StorageService, bootstrap, migrate
from ear_storage.core_deployment import core_identity_policies, core_mvp_registry
from ear_storage.http import create_app
from ear_storage.location_upload import (
    READ_TYPES,
    LocationUploadPolicy,
    _record,
    bootstrap_location_upload,
)
from ear_storage.relay import RelayConfig, RelayStore, run_relay
from ear_storage.repository import Projection
from ear_storage.schema import connection
from ear_storage_client import AppendRaw, Context, Create, PermissionDenied, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.worker_transactions import CommitJournal
from fastapi import Request
from fastapi.testclient import TestClient
from nats.js.errors import NotFoundError
from starlette.responses import Response

from .test_api_gateway_integration import loopback
from .test_http_postgres import live_server
from .test_relay import reader

CONFIG = MatchConfig(100)
PATH = "/v1/location-intake"
PUBLIC = "/v1/location-uploads"
A = {"sampled_at": "1970-01-02T03:04:05.123456+05:45", "latitude": 10, "longitude": 0}
B = {"sampled_at": "2025-01-01T01:01:01Z", "latitude": 30, "longitude": -40}


def auth(issued):
    return {"Authorization": "Bearer " + issued.token}


@pytest.fixture
def scope(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn, core_mvp_registry())
    bootstrap_location_upload(pg_dsn)
    bootstrap_location_upload(pg_dsn)
    operator = AuthOperator(pg_dsn)
    issued = operator.issue_principal(CHANNEL, read_types=READ_TYPES)
    return operator, issued, LocationUploadPolicy(issued.principal_id)


def test_canonical_upload_id_uses_exact_sample_time_and_numeric_tuple():
    one = LocationUpload.model_validate({"points": [A, B]})
    other = LocationUpload.model_validate(
        {
            "points": [
                B,
                {
                    **A,
                    "sampled_at": "1970-01-01T21:19:05.123456Z",
                    "latitude": 10.0,
                    "longitude": -0.0,
                },
            ]
        }
    )
    assert one.id == other.id and one.points[0].id == other.points[1].id
    changed = LocationUpload.model_validate(
        {"points": [{**A, "sampled_at": "1970-01-02T03:04:05.123457+05:45"}, B]}
    )
    assert one.id != changed.id and one.points[0].id != changed.points[0].id


@pytest.mark.postgres
def test_atomic_receipt_dedupe_restarts_concurrency_and_exact_scope(pg_dsn, scope, monkeypatch):
    operator, issued, policy = scope
    second = operator.issue_principal(CHANNEL, read_types=READ_TYPES)
    adapter = operator.issue_principal("adapter", read_types={"gps_point"})
    store = PostgresStorage(pg_dsn).client("adapter")
    service = StorageService(pg_dsn, location_upload_policy=policy)
    with pytest.raises(PermissionDenied):
        service.client(issued.token).write(
            [AppendRaw(_record(LocationPoint.model_validate(B)))], Context.system()
        )

    def refuse_global_projection(*_args, **_kwargs):
        raise AssertionError("GPS intake must not open the global batch projection")

    monkeypatch.setattr(Projection, "load", refuse_global_projection)
    with TestClient(create_app(service)) as http:
        assert http.post(PATH, headers=auth(second), json={"points": [A]}).status_code == 403
        assert http.post(PATH, headers=auth(adapter), json={"points": [A]}).status_code == 403
        assert http.get(PATH, headers=auth(issued)).json() == {"items": []}
        with ThreadPoolExecutor(4) as pool:
            results = list(
                pool.map(
                    lambda _: http.post(PATH, headers=auth(issued), json={"points": [A, B]}),
                    range(4),
                )
            )
        assert sorted(r.status_code for r in results) == [200, 200, 200, 201], [
            r.text for r in results
        ]
        upload_id = results[0].json()["id"]
        result = http.post(PATH, headers=auth(issued), json={"points": [B, A]})
        assert result.status_code == 200 and result.json()["id"] == upload_id
        assert http.post(PATH, headers=auth(issued), json={"points": [B]}).status_code == 201
    assert store.count(Query("gps_point")) == 2
    assert store.type_revision("gps_point") == 2
    records = store.query(Query("gps_point")).items
    assert all(
        isinstance(r, SequentialRecord)
        and r.preprocessor_id == "location-upload"
        and r.preprocessor_version == "1"
        and r.collection_channel_id == "manual-web-gps"
        and r.display_text.startswith("手动定位：")
        for r in records
    )
    assert records[0].payload["sampled_at"] == A["sampled_at"]
    with connection(pg_dsn) as conn:
        assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (2,)
    with TestClient(create_app(StorageService(pg_dsn, location_upload_policy=policy))) as http:
        detail = http.get(f"{PATH}/{upload_id}", headers=auth(issued)).json()
        assert detail["state"] == "accepted" and detail["point_count"] == 2
        assert [p["place_label"] for p in detail["points"]] == [None, None]
        assert len(http.get(PATH, headers=auth(issued)).json()["items"]) == 2
        operator.set_grants(issued.principal_id, read_types={"gps_point"})
        assert http.get(PATH, headers=auth(issued)).status_code == 403
        assert http.post(PATH, headers=auth(issued), json={"points": [A]}).status_code == 403
        operator.revoke(issued.principal_id)
        assert http.get(PATH, headers=auth(issued)).status_code == 401
    with TestClient(
        create_app(
            StorageService(pg_dsn, location_upload_policy=LocationUploadPolicy(second.principal_id))
        )
    ) as http:
        assert http.get(f"{PATH}/{upload_id}", headers=auth(second)).status_code == 404


@pytest.mark.postgres
@pytest.mark.parametrize("collide", ["id", "dedup_key"])
def test_unrelated_row_does_not_reconcile_or_partially_write(pg_dsn, scope, collide):
    _operator, issued, policy = scope
    upload = LocationUpload.model_validate({"points": [A, B]})
    point = upload.points[1]
    false = _record(point).model_copy(
        update=(
            {"collection_channel_id": "different-gps-channel"}
            if collide == "id"
            else {"id": new_id()}
        )
    )
    store = PostgresStorage(pg_dsn).client("adapter")
    store.write([AppendRaw(false)], Context.system()).check()
    with TestClient(create_app(StorageService(pg_dsn, location_upload_policy=policy))) as http:
        failed = http.post(PATH, headers=auth(issued), json={"points": [A, B]})
        assert failed.status_code == 409
        assert http.get(PATH, headers=auth(issued)).json() == {"items": []}
    assert store.get(upload.points[0].id) is None


@pytest.mark.postgres
@pytest.mark.nats
def test_public_api_uses_one_real_attribution_worker_and_no_history_replay(
    pg_dsn, nats_server, scope, tmp_path
):
    operator, issued, policy = scope
    p = core_identity_policies()["location_attribution"]
    attributed = operator.issue_principal(
        p.module, read_types=p.reads, subscribe_types=p.subscriptions
    )
    operator.reserve_consumer_identity("location_attribution", attributed.principal_id)
    api_identity = operator.issue_principal("api")
    suffix = new_id().replace("-", "")
    relay_config = RelayConfig(
        servers=(nats_server.url,),
        token=nats_server.token,
        stream="EAR_IT_" + suffix,
        prefix="ear_it_" + suffix,
        timeout=2,
        max_bytes=1024 * 1024,
        max_msgs=1000,
    )
    service = StorageService(pg_dsn, relay_config=relay_config, location_upload_policy=policy)

    def relay():
        return asyncio.run(run_relay(RelayStore(pg_dsn, relay_config), once=True))

    async def cleanup():
        async with reader(relay_config) as js:
            with suppress(NotFoundError):
                await js.delete_stream(relay_config.stream)

    try:
        with (
            live_server(service) as url,
            RemoteStorageClient(attributed.token, url) as owner,
            closing(
                CommitJournal(tmp_path / "location-worker", namespace="test-location-worker")
            ) as journal,
        ):
            known = _record(
                LocationPoint.model_validate({**B, "latitude": 10.0, "longitude": 0.0})
            ).model_copy(update={"id": new_id(), "collection_channel_id": "reference-gps-channel"})
            adapter = PostgresStorage(pg_dsn).client("adapter")
            adapter.write([AppendRaw(known)], Context.system()).check()
            owner.write(
                [Create("place", new_id(), {"name": "Synthetic room", "references": [known.id]})],
                Context.system(),
            ).check()
            relay()
            worker = AttributionService.business(owner, config=CONFIG, journal=journal)
            # The already archived known point stays untouched.
            worker.subscribe()
            conf = Settings.model_validate(
                {
                    "storage_url": url,
                    "public_origin": "http://testserver",
                    "location_upload_owner": "owner",
                    "location_upload_storage_token": issued.token,
                    "bindings": [
                        {
                            "subject": "owner",
                            "role": "user",
                            "token": "u" * 43,
                            "storage_token": api_identity.token,
                        }
                    ],
                }
            )
            h = {
                "Authorization": "Bearer " + "u" * 43,
                "Origin": "http://testserver",
                "X-Location-Upload-Confirm": "true",
            }
            with TestClient(api_app(conf)) as http:
                r = http.post(PUBLIC, headers=h, json={"points": [A, B]})
                assert r.status_code == 202, r.text
                location = PUBLIC + "/" + r.json()["id"]
                assert http.get(location, headers=h).json()["state"] == "accepted"
                assert relay().delivered == 2
                owner.run_until_idle()
                result = http.get(location, headers=h)
                assert result.status_code == 200, result.text
                detail = result.json()
                assert detail["state"] == "processed"
                assert [p["place_label"] for p in detail["points"]] == ["Synthetic room", None]
                assert all(
                    set(p) == {"latitude", "longitude", "sampled_at", "place_label"}
                    for p in detail["points"]
                )
                assert http.get(PUBLIC, headers=h).json()["items"][0]["state"] == "processed"
                before = owner.count(Query("place_attribution"))
                assert before == 2
                assert http.post(PUBLIC, headers=h, json={"points": [B, A]}).status_code == 200
                with connection(pg_dsn) as conn:
                    events = [
                        DataChanged.model_validate_json(row[0])
                        for row in conn.execute("SELECT event_text FROM storage.outbox")
                    ]
                assert len([e for e in events if e.data_type == "gps_point"]) == 3
                relay()
                owner.run_until_idle()
                assert owner.count(Query("place_attribution")) == before
    finally:
        asyncio.run(cleanup())


@pytest.mark.postgres
def test_commit_response_lost_then_read_receipt_and_retry_manually(pg_dsn, scope):
    operator, issued, policy = scope
    api_identity = operator.issue_principal("api")
    storage = create_app(StorageService(pg_dsn, location_upload_policy=policy))
    commits_seen = []

    @storage.middleware("http")
    async def lose_first_response(request: Request, call_next):
        result = await call_next(request)
        if request.method == "POST" and request.url.path == PATH:
            commits_seen.append(result.status_code)
            if len(commits_seen) == 1:
                assert result.status_code == 201
                return Response("synthetic lost receipt", status_code=503)
        return result

    with loopback(storage) as url:
        config = Settings.model_validate(
            {
                "storage_url": url,
                "public_origin": "http://testserver",
                "location_upload_owner": "owner",
                "location_upload_storage_token": issued.token,
                "bindings": [
                    {
                        "subject": "owner",
                        "role": "user",
                        "token": "u" * 43,
                        "storage_token": api_identity.token,
                    }
                ],
            }
        )
        headers = {
            "Authorization": "Bearer " + "u" * 43,
            "Origin": "http://testserver",
            "X-Location-Upload-Confirm": "true",
        }
        with TestClient(api_app(config)) as http:
            response = http.post(PUBLIC, headers=headers, json={"points": [A]})
            assert response.status_code == 503, response.text
            assert commits_seen == [201]
        with TestClient(api_app(config)) as reopened:
            listing = reopened.get(PUBLIC, headers=headers).json()
            assert len(listing["items"]) == 1
            receipt = listing["items"][0]
            assert receipt["state"] == "accepted"
            assert reopened.get(PUBLIC + "/" + receipt["id"], headers=headers).status_code == 200
            assert reopened.get(PUBLIC + "/" + new_id(), headers=headers).status_code == 404
            assert commits_seen == [201]
            same = reopened.post(PUBLIC, headers=headers, json={"points": [A]})
            assert same.status_code == 200 and same.json()["id"] == receipt["id"]
            assert commits_seen == [201, 200]
    with connection(pg_dsn) as conn:
        assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (1,)
