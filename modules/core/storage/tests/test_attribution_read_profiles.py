"""Public commands resolve strictly within each account and attribution domain."""

from dataclasses import replace
from typing import cast

import pytest
from ear_api.business import attribution_owner, feedback_status, submit_feedback
from ear_api.config import Binding
from ear_api.models import FeedbackInput
from ear_api.upstream import GatewayError
from ear_contracts import Registry, new_id
from ear_extraction.attribution_reads import relations_for
from ear_extraction.domain import Interval
from ear_extraction.segmentation import inputs
from ear_recording_attribution.matching import MatchConfig
from ear_recording_attribution.service import AttributionService
from ear_storage.core_deployment import core_mvp_registry
from ear_storage_client import AppendRaw, Context, MemoryStorage, ProtocolError, Query
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_sequential
from pydantic import ValidationError


class Local:
    def __init__(self, store, marker: str | None):
        self.client = store.client("api")
        self.registry = store.registry
        self.marker = marker

    @property
    def upstream(self) -> RemoteStorageClient:
        return cast(RemoteStorageClient, self)  # in-memory transport stub for unit tests

    def __getattr__(self, name):
        return getattr(self.client, name)

    def registry_metadata(self):
        return self.registry, self.marker

    def write(self, ops, context, **kwargs):
        return self.client.write(ops, context)


def binding(subject):
    return Binding.model_validate(
        {"subject": subject, "role": "user", "token": "a" * 43, "storage_token": "b" * 43}
    )


def test_feedback_requires_authenticated_split_profile_and_trusted_core_relations():
    split = core_mvp_registry()
    api = Local(MemoryStorage(registry=split), "unavailable")
    for mode in (None, "unavailable", "legacy"):
        api.marker = mode
        with pytest.raises(GatewayError, match="attribution_profile_unavailable"):
            attribution_owner(api.upstream, {})
    wrong = dict(split.data_types)
    wrong["place_attribution"] = replace(wrong["place_attribution"], writer="other")
    with pytest.raises(ProtocolError):
        relations_for(Registry(wrong, split.event_publishers, split.core_types))
    with pytest.raises(ProtocolError):
        relations_for(Registry(split.data_types, {}, frozenset()))


def test_split_account_scoped_feedback_worker_receipt_and_extraction():
    registry = core_mvp_registry()
    storage = MemoryStorage(registry=registry)
    api = Local(storage, "split")
    foreign = Local(MemoryStorage(registry=registry), "split")
    writer = AttributionService.business(
        storage.client("recording_attribution"), config=MatchConfig(0.8)
    )
    voice = make_sequential(
        "voiceprint",
        {"model_version": "test", "embedding": {"values": [1.0], "shape": [1]}},
        start="2026-11-05T00:00:00Z",
    )
    event = storage.client("adapter").write([AppendRaw(voice)], Context.system()).check().events[0]
    writer.handle(event)
    [attr] = api.query(Query("person_attribution")).items
    command = {
        "kind": "confirm_attribution",
        "subject_id": voice.id,
        "target_id": attr.payload["target_id"],
    }
    request_id = new_id()
    for untrusted in ("recording_attribution", "location_attribution"):
        with pytest.raises(ValidationError):
            FeedbackInput.model_validate(
                {"request_id": request_id, "module": untrusted, "command": command}
            )
    feedback = FeedbackInput(request_id=request_id, module="attribution", command=command)
    with pytest.raises(GatewayError, match="not_found"):
        submit_feedback(foreign.upstream, binding("second"), feedback)
    assert not foreign.query(Query("feedback")).items
    fid = submit_feedback(api.upstream, binding("first"), feedback)["feedback_id"]
    writer.handle(storage.events[-1])
    assert api.get(fid).payload["module"] == "recording_attribution"
    assert (
        feedback_status(api.upstream, fid)["completion_source"]
        == "recording_attribution_feedback_result"
    )
    assert api.get(attr.id).payload["user_protected"] is True
    with api.snapshot() as reader:
        data = inputs(
            reader,
            Interval.model_validate(
                {"start": "2026-11-04T23:59:59Z", "end": "2026-11-05T00:01:00Z"}
            ),
        )
        assert [r.id for r in data.attributions] == [attr.id]
        assert [r.id for r in data.entities] == [attr.payload["target_id"]]
    gps = make_sequential(
        "gps_point", {"latitude": 1.0, "longitude": 0.0}, start="2026-11-05T00:00:00Z"
    )
    storage.client("adapter").write([AppendRaw(gps)], Context.system()).check()
    assert (
        attribution_owner(api.upstream, {"kind": "create_place", "gps_ids": [gps.id]})
        == "location_attribution"
    )
    for bad in (
        {**command, "subject_id": gps.id},
        {"kind": "create_place", "gps_ids": [voice.id]},
        {"kind": "reattribute_range"},
    ):
        with pytest.raises(GatewayError):
            attribution_owner(api.upstream, bad)


@pytest.mark.postgres
def test_postgres_authenticated_domain_reads_and_receipts(pg_dsn, tmp_path):
    import json
    from contextlib import ExitStack
    from types import SimpleNamespace

    from ear_api.app import create_app as api_app
    from ear_api.config import Settings
    from ear_location_attribution.matching import MatchConfig as GeoConfig
    from ear_location_attribution.service import AttributionService as Geo
    from ear_storage import migrate
    from ear_storage.auth import AuthOperator
    from ear_storage.core_deployment import bootstrap_core, init_core_identities
    from ear_storage.http import create_app as storage_app
    from ear_storage.service import StorageService
    from ear_storage_client.worker_transactions import CommitJournal
    from fastapi.testclient import TestClient

    from .test_api_attribution_runtime import event_for
    from .test_api_gateway_integration import loopback

    migrate(pg_dsn)
    bootstrap_core(pg_dsn)
    dest = tmp_path / "private" / "credentials.json"
    init_core_identities(pg_dsn, dest)
    creds = json.loads(dest.read_text())["credentials"]
    limited = AuthOperator(pg_dsn).issue_principal("api", read_types=["feedback"])
    with ExitStack() as stack:
        url = stack.enter_context(loopback(storage_app(StorageService(pg_dsn))))

        def client(token):
            return stack.enter_context(RemoteStorageClient(token, url))

        no_grants = client(limited.token)
        visible, mode = no_grants.registry_metadata()
        assert mode == "split" and "person" not in visible.data_types
        storage = client(creds["api_user"]["token"])
        writer = client(creds["recording_attribution"]["token"])
        adapter = client(creds["adapter"]["token"])
        journal = CommitJournal(tmp_path / "journal", namespace="synthetic-account")
        stack.callback(journal.close)
        worker = AttributionService.business(writer, config=MatchConfig(0.8), journal=journal)
        voice = make_sequential(
            "voiceprint",
            {"model_version": "test", "embedding": {"values": [1.0], "shape": [1]}},
            start="2026-11-05T00:00:00Z",
        )
        event = adapter.write([AppendRaw(voice)], Context.system()).check().events[0]
        worker.handle(event)
        [attr] = storage.query(Query("person_attribution")).items
        settings = Settings.model_validate(
            {
                "storage_url": url,
                "bindings": [
                    {
                        "subject": "first",
                        "role": "user",
                        "token": "a" * 43,
                        "storage_token": creds["api_user"]["token"],
                    }
                ],
            }
        )
        http = stack.enter_context(
            TestClient(api_app(settings), headers={"Authorization": "Bearer " + "a" * 43})
        )
        base = f"/v1/records/person_attribution/{attr.id}"
        assert http.get(base + "?version=1").json()["id"] == attr.id
        assert http.get(base + "/history").json()["items"][0]["data_type"] == "person_attribution"
        for path in ("", f"/{attr.id}", f"/{attr.id}/history"):
            assert http.get("/v1/records/attribution" + path).status_code == 404
        assert http.get(f"/v1/records/place_attribution/{attr.id}").status_code == 404
        command = {
            "kind": "confirm_attribution",
            "subject_id": voice.id,
            "target_id": attr.payload["target_id"],
        }
        # A principal unable to read the referenced person cannot route this
        # command even though the storage endpoint attests a split schema.
        # Its authorized batch read does not distinguish inaccessible from absent IDs.
        with pytest.raises(GatewayError, match="not_found"):
            submit_feedback(
                no_grants,
                binding("limited"),
                FeedbackInput(request_id=new_id(), module="attribution", command=command),
            )
        assert not storage.query(Query("feedback")).items
        assert (
            http.post(
                "/v1/feedback",
                json={"request_id": new_id(), "module": "location_attribution", "command": command},
            ).status_code
            == 422
        )
        resp = http.post(
            "/v1/feedback",
            json={"request_id": new_id(), "module": "attribution", "command": command},
        )
        assert resp.status_code == 202, resp.text
        fid = resp.json()["feedback_id"]
        persisted = storage.get(fid)
        assert persisted is not None and persisted.payload["module"] == "recording_attribution"
        worker.handle(event_for(SimpleNamespace(dsn=pg_dsn), fid))
        result = http.get(f"/v1/feedback/{fid}/status").json()
        assert (
            result["status"] == "succeeded"
            and result["completion_source"] == "recording_attribution_feedback_result"
        )
        assert [
            r["version"]
            for r in http.get(f"/v1/records/person_attribution/{attr.id}/history").json()["items"]
        ] == [1, 2]
        gps = make_sequential(
            "gps_point", {"latitude": 1.0, "longitude": 0.0}, start="2026-11-05T00:00:01Z"
        )
        geo_journal = CommitJournal(tmp_path / "geo-journal", namespace="synthetic-account-geo")
        stack.callback(geo_journal.close)
        geo = Geo.business(
            client(creds["location_attribution"]["token"]),
            config=GeoConfig(100),
            journal=geo_journal,
        )
        geo.handle(adapter.write([AppendRaw(gps)], Context.system()).check().events[0])
        resp = http.post(
            "/v1/feedback",
            json={
                "request_id": new_id(),
                "module": "attribution",
                "command": {"kind": "create_place", "gps_ids": [gps.id], "name": "synthetic"},
            },
        )
        assert resp.status_code == 202
        fid = resp.json()["feedback_id"]
        persisted = storage.get(fid)
        assert persisted is not None and persisted.payload["module"] == "location_attribution"
        geo.handle(event_for(SimpleNamespace(dsn=pg_dsn), fid))
        result = http.get(f"/v1/feedback/{fid}/status").json()
        assert (
            result["status"] == "succeeded"
            and result["completion_source"] == "location_attribution_feedback_result"
        )
        for relation in ("person_attribution", "place_attribution"):
            page = http.get("/v1/records/" + relation, params={"limit": 8}).json()
            assert page["items"] and all(r["data_type"] == relation for r in page["items"])
