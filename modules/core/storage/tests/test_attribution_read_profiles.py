"""Public feedback/read compatibility across isolated storage ownership profiles."""

from dataclasses import replace
from typing import cast

import pytest
from ear_api.business import attribution_owner, feedback_status, submit_feedback
from ear_api.config import Binding
from ear_api.models import FeedbackInput
from ear_api.upstream import GatewayError
from ear_contracts import DEFAULT_REGISTRY, Registry, new_id
from ear_extraction.attribution_reads import relations_for
from ear_extraction.domain import Interval
from ear_extraction.segmentation import inputs
from ear_recording_attribution.matching import MatchConfig
from ear_recording_attribution.service import AttributionService
from ear_storage.core_deployment import core_mvp_registry
from ear_storage.service import _attribution_mode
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


def test_existing_data_remain_legacy_and_no_untrusted_or_partial_fallback():
    legacy = core_mvp_registry()
    assert _attribution_mode(legacy) == "legacy"
    split = core_mvp_registry(split=True)
    assert _attribution_mode(split) == "split"
    broken = dict(split.data_types)
    broken["location_attribution_feedback_result"] = replace(
        broken["location_attribution_feedback_result"], writer="other"
    )
    malformed = Registry(broken, split.event_publishers, split.core_types)
    assert _attribution_mode(malformed) == "unavailable"
    restricted = Local(MemoryStorage(registry=legacy), None)
    assert attribution_owner(restricted.upstream, {}) == "attribution"
    restricted.registry = Registry({}, {}, frozenset())
    with pytest.raises(ProtocolError):
        attribution_owner(
            restricted.upstream, {}
        )  # Old server with an incomplete visible registry.
    restricted.marker = "legacy"
    assert attribution_owner(restricted.upstream, {}) == "attribution"  # trusted server signal
    restricted.marker = "unavailable"
    with pytest.raises(GatewayError):
        attribution_owner(restricted.upstream, {})
    restricted.registry = Registry(split.data_types, {}, DEFAULT_REGISTRY.core_types)
    with pytest.raises(ProtocolError):
        relations_for(restricted.registry)  # similarly named plugin types are not proof


def test_split_account_scoped_feedback_worker_receipt_and_extraction():
    registry = core_mvp_registry(split=True)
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
    assert not api.query(Query("attribution_feedback_result")).items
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
def test_postgres_split_authenticated_api_old_ids_and_receipt(pg_dsn, tmp_path):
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
    bootstrap_core(pg_dsn, split=True)
    dest = tmp_path / "private" / "credentials.json"
    init_core_identities(pg_dsn, dest, split=True)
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
        for dtype in ("attribution", "person_attribution"):
            base = f"/v1/records/{dtype}/{attr.id}"
            assert http.get(base + "?version=1").json()["id"] == attr.id
            assert (
                http.get(base + "/history").json()["items"][0]["data_type"] == "person_attribution"
            )
        assert http.get(f"/v1/records/attribution/{voice.id}").status_code == 404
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
            for r in http.get(f"/v1/records/attribution/{attr.id}/history").json()["items"]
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
        route = "/v1/records/attribution"
        first = http.get(route, params={"limit": 1}).json()
        second = http.get(route, params={"limit": 1, "cursor": first["next_cursor"]}).json()
        assert [r["data_type"] for r in [*first["items"], *second["items"]]] == [
            "person_attribution",
            "place_attribution",
        ]
        assert second["next_cursor"] is None


def test_legacy_list_cursor_merges_ties_and_is_bound_to_scope_and_filters():
    from ear_api.attribution_pages import split_page
    from ear_location_attribution.matching import MatchConfig as GeoConfig
    from ear_location_attribution.service import AttributionService as Geo

    store = MemoryStorage(registry=core_mvp_registry(split=True))
    reader = store.client("api")
    recording = AttributionService.business(
        store.client("recording_attribution"), config=MatchConfig(0.8)
    )
    location = Geo.business(store.client("location_attribution"), config=GeoConfig(100))
    for i, is_voice in enumerate((True, False, True, False, True, False)):
        kind, payload, worker = (
            (
                "voiceprint",
                {"embedding": {"values": [1.0], "shape": [1]}, "model_version": "v"},
                recording,
            )
            if is_voice
            else ("gps_point", {"latitude": 0, "longitude": 0}, location)
        )
        material = make_sequential(kind, payload, start=f"2026-11-05T00:00:0{i // 2}Z")
        event = (
            store.client("adapter").write([AppendRaw(material)], Context.system()).check().events[0]
        )
        worker.handle(event)
    expected = sorted(
        [
            row
            for kind in ("person_attribution", "place_attribution")
            for row in reader.query(Query(kind)).items
        ],
        key=lambda row: (row.event_start, row.id),
    )
    for size in (1, 2, 3, 6, 20):
        query = Query("attribution", limit=size)
        page = split_page(reader, query, binding("a"))
        actual = list(page.items)
        if page.next_cursor:
            for bad in (
                replace(query, cursor=page.next_cursor, include_superseded=True),
                replace(query, cursor=page.next_cursor + "x"),
            ):
                with pytest.raises(GatewayError, match="invalid_cursor"):
                    split_page(reader, bad, binding("a"))
            with pytest.raises(GatewayError, match="invalid_cursor"):
                split_page(reader, replace(query, cursor=page.next_cursor), binding("b"))
        for _ in range(8):
            if page.next_cursor is None:
                break
            page = split_page(reader, replace(query, cursor=page.next_cursor), binding("a"))
            actual.extend(page.items)
        assert actual == expected
        assert page.next_cursor is None


def test_sealed_legacy_feedback_replay_never_reappends_or_changes_domain():
    legacy = Local(MemoryStorage(registry=core_mvp_registry()), "legacy")
    body = FeedbackInput(
        request_id=new_id(),
        module="attribution",
        command={"kind": "rename", "target_id": new_id(), "name": "synthetic"},
    )
    accepted = submit_feedback(legacy.upstream, binding("account"), body)
    # Imported raw feedback retains immutable old envelope (no old writer running).
    legacy.registry = core_mvp_registry(split=True)
    legacy.marker = "split"

    def forbid_write(*args, **kwargs):
        pytest.fail("legacy feedback must not be resubmitted to either writer")

    legacy.write = forbid_write
    assert submit_feedback(legacy.upstream, binding("account"), body) == accepted
    other = body.model_copy(update={"command": {**body.command, "name": "changed"}})
    with pytest.raises(GatewayError, match="feedback_replay_conflict"):
        submit_feedback(legacy.upstream, binding("account"), other)
