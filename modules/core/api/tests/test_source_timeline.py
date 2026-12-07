"""Synthetic ASGI + SDK timeline projections; no devices or live private records."""

import httpx
import pytest
from ear_api.app import create_app
from ear_api.upstream import Upstream
from ear_contracts import new_id
from ear_contracts.sequential import SequentialRecord
from ear_storage_client.queries import Page
from ear_storage_client.wire import decode_read, encode_read_result
from fastapi.testclient import TestClient
from pydantic import ValidationError

from .conftest import STORAGE_USER, headers, settings
from .test_evidence import END, NOW, START, MockWire

BASE = "/v1/source-timeline"
URL = f"{BASE}?start={START}&end={END}"


class TimelineWire(MockWire):
    def handle(self, request):
        if request.url.path == "/v1/registry":
            assert request.headers["authorization"] == "Bearer " + STORAGE_USER
            types = {
                kind: {"kind": "raw_record", "writer": "test", "is_sequential_record": True}
                for kind in (
                    "novel_sensor",
                    "chat_message",
                    "gps_point",
                    "audio_ref",
                    "transcript_segment",
                )
            }
            types["chat_message"]["writer"] = "adapter"
            types["feedback"] = {"kind": "raw_record", "writer": "api"}
            return httpx.Response(
                200,
                json={
                    "codec": 1,
                    "core_types": ["chat_message"],
                    "registry": {"data_types": types, "event_publishers": {}},
                },
            )
        if request.url.path == "/v1/read":
            parsed, args = decode_read(request.content)
            if parsed.method == "type_revision":
                assert request.headers["authorization"] == "Bearer " + STORAGE_USER
                if args["data_type"] in self.reader.denied_types:
                    return httpx.Response(403)
                return httpx.Response(200, text=encode_read_result("type_revision", 0))
        return super().handle(request)


@pytest.fixture
def reader():
    wire = TimelineWire()
    config = settings("http://storage.invalid", chat_evidence_read=True)
    upstream = Upstream(config, transport=httpx.MockTransport(wire.handle))
    with TestClient(create_app(config, upstream=upstream)) as client:
        yield wire, client


def record(channel):
    return SequentialRecord(
        id=new_id(),
        version=1,
        data_type="novel_sensor",
        event_start=NOW,
        event_end=NOW,
        ingested_at=NOW,
        collection_channel_id=channel,
        preprocessor_id="synthetic",
        preprocessor_version="0.1",
        dedup_key="sample-01",
        payload={"private": "SECRET"},
        display_text="显示" * 1200,
    )


def test_discovery_is_flag_and_permission_scoped(reader):
    wire, client = reader
    assert client.get(BASE).status_code == 401
    wire.reader.denied_types.add("gps_point")
    assert client.get(BASE, headers=headers()).json() == {
        "kinds": ["audio_ref", "chat_message", "novel_sensor", "transcript_segment"]
    }
    assert wire.reader.queries == []
    assert client.get(URL + "&kind=feedback&view=records", headers=headers()).status_code == 404
    assert wire.reader.queries == []


def test_registered_new_type_is_readable_without_a_per_kind_adapter(gateway):
    from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec
    from ear_storage_client import AppendRaw, Context, MemoryStorage
    from ear_storage_client.testing import make_sequential

    client, wire, _ = gateway
    kind = "synthetic_lamp"
    registry = DEFAULT_REGISTRY.extend(
        DataTypeSpec(kind, "raw_record", "test", is_sequential_record=True)
    )
    wire.storage = MemoryStorage(registry=registry)
    wire.client = wire.storage.client("api")
    writer = wire.storage.client("test")
    for channel in ("test-a", "test-b"):
        row = make_sequential(
            kind,
            {"secret": 42},
            start=NOW,
            collection_channel_id=channel,
            dedup_key="sample-1",
            display_text=f"light observed on {channel}",
        )
        for _ in range(2):
            writer.write([AppendRaw(row)], Context.system()).check()
    assert kind in client.get(BASE, headers=headers()).json()["kinds"]
    reply = client.get(
        URL + f"&kind={kind}&view=records&collection_channel_id=test-b&limit=1", headers=headers()
    )
    assert reply.status_code == 200
    assert reply.json()["next_cursor"] is None
    [item] = reply.json()["items"]
    assert item["collection_channel_id"] == "test-b"
    assert item["display_text"] == "light observed on test-b"
    assert "secret" not in reply.text


def test_new_type_is_channel_filtered_and_projected_without_payload_or_joins(reader):
    wire, client = reader
    a, b = record("synthetic-a"), record("synthetic-b")
    wire.reader.query_fn = lambda _: Page((a, b), "more")
    path = URL + "&kind=novel_sensor&collection_channel_id=synthetic-b"
    assert (
        client.get(path, headers={**headers(), "Origin": "https://outside.invalid"}).status_code
        == 403
    )
    result = client.get(path, headers=headers())
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert result.json()["next_cursor"] == "more"
    [item] = result.json()["items"]
    assert item == {
        "id": b.id,
        "kind": "novel_sensor",
        "collection_channel_id": "synthetic-b",
        "preprocessor_id": "synthetic",
        "preprocessor_version": "0.1",
        "display_text": "显示" * 1000,
        "truncated": True,
        "start": START,
        "end": START,
    }
    assert wire.reader.queries[-1].collection_channel_id == "synthetic-b"
    assert "SECRET" not in result.text and not wire.reader.gets
    wire.reader.query_fn = lambda _: Page((a,), "more")
    assert client.get(path, headers=headers()).json() == {"items": [], "next_cursor": "more"}
    wire.reader.denied_types.add("novel_sensor")
    assert client.get(path + "&cursor=more", headers=headers()).status_code == 403


@pytest.mark.parametrize(
    "query",
    [
        "kind=BAD",
        "kind=novel_sensor&limit=17",
        "kind=novel_sensor&collection_channel_id=",
        "kind=novel_sensor&start=x",
    ],
)
def test_timeline_rejects_invalid_queries_before_storage(reader, query):
    wire, client = reader
    assert client.get(URL + "&" + query, headers=headers()).status_code == 422
    assert not wire.requests


def test_chat_default_off_and_dst_window():
    wire = TimelineWire()
    config = settings("http://storage.invalid")
    upstream = Upstream(config, transport=httpx.MockTransport(wire.handle))
    with TestClient(create_app(config, upstream=upstream)) as client:
        assert "chat_message" not in client.get(BASE, headers=headers()).json()["kinds"]
        assert client.get(URL + "&kind=chat_message", headers=headers()).status_code == 404
    from ear_sequential_records.source_timeline import window

    assert window("2026-11-01T04:00:00Z", "2026-11-02T05:00:00Z").start.hour == 4
    with pytest.raises(ValueError):
        window("2026-11-01T04:00:00Z", "2026-11-02T07:00:00Z")


def legacy_record(kind, channel, **payload):
    from .test_evidence import raw

    return raw(kind, **payload).model_copy(update={"collection_channel_id": channel})


def test_timeline_verifies_old_ear_transcript_provenance_and_preserves_sparse_cursor(reader):
    wire, client = reader
    old_audio = legacy_record("audio_ref", "channel-a", upstream={"service": "ear"})
    new_audio = legacy_record("audio_ref", "channel-b", upstream={"service": "ear-native"})
    old = legacy_record("transcript_segment", "channel-a", audio_ref_id=old_audio.id, text="旧录音")
    new = legacy_record("transcript_segment", "channel-b", audio_ref_id=new_audio.id, text="新采集")
    forged = legacy_record(
        "transcript_segment", "channel-b", audio_ref_id=old_audio.id, text="不匹配"
    )
    wire.reader.records.update({old_audio.id: old_audio, new_audio.id: new_audio})
    wire.reader.query_fn = lambda q: Page((old, new, forged), "next-page")
    path = URL + "&kind=transcript_segment&source=legacy-ear"
    response = client.get(path, headers=headers())
    assert response.status_code == 200
    assert response.json()["next_cursor"] == "next-page"
    [item] = response.json()["items"]
    assert item["id"] == old.id and item["source"] == "legacy-ear" and item["text"] == "旧录音"
    assert "audio_ref_id" not in item
    assert wire.reader.gets == [old_audio.id, new_audio.id, old_audio.id]
    wire.reader.denied_ids.add(old_audio.id)
    assert client.get(path, headers=headers()).json() == {"items": [], "next_cursor": "next-page"}
    all_rows = client.get(URL + "&kind=transcript_segment", headers=headers()).json()
    assert [r["source"] for r in all_rows["items"]] == ["other", "native-ear", "other"]


def test_timeline_chat_is_projected_and_requires_current_type_grant(reader):
    wire, client = reader
    chat = legacy_record(
        "chat_message",
        "channel-chat",
        source_system="librechat",
        role="assistant",
        text="字" * 2300,
        reasoning="PRIVATE",
        text_file_ref="PRIVATE",
        tool_calls=["PRIVATE"],
    )
    foreign = legacy_record("chat_message", "other", source_system="other", text="OTHER")
    wire.reader.query_fn = lambda q: Page((chat, foreign), None)
    path = URL + "&kind=chat_message&source=librechat"
    assert client.get(path).status_code == 401
    assert (
        client.get(path, headers={**headers(), "Origin": "https://outside.invalid"}).status_code
        == 403
    )
    result = client.get(path, headers=headers())
    assert result.status_code == 200
    [item] = result.json()["items"]
    assert set(item) == {
        "id",
        "kind",
        "source",
        "start",
        "end",
        "title",
        "text",
        "truncated",
        "role",
    }
    assert item["source"] == "librechat" and item["role"] == "assistant"
    assert item["truncated"] and len(item["text"]) == 2000
    assert "PRIVATE" not in result.text and "OTHER" not in result.text
    assert result.headers["cache-control"] == "no-store"
    assert all(token == STORAGE_USER for _, token in wire.requests)
    assert client.get("/v1/records/chat_message", headers=headers()).status_code == 404
    wire.reader.denied_types.add("chat_message")
    assert client.get(path, headers=headers()).status_code == 403


@pytest.mark.parametrize(
    "query",
    [
        "kind=voiceprint&source=all",
        "kind=audio_ref&source=librechat",
        "kind=audio_ref&source=bad",
        "kind=audio_ref&source=all&collection_channel_id=x",
    ],
)
def test_legacy_selectors_are_closed(reader, query):
    wire, client = reader
    assert client.get(URL + "&" + query, headers=headers()).status_code == 422
    assert not wire.requests


def test_opt_in_projected_clock_filters_sparse_page_after_projection():
    from ear_sequential_records import source_timeline
    from ear_storage_client import MemoryStorage

    from .test_evidence import WINDOW

    class Projection:
        def page(self, reader, kind, time, limit, cursor, *, subject, surface):
            assert surface == "source-timeline/channel/missing"
            return Page((record("other"),), "next")

        def interval(self, row):
            return row.event_start, row.event_end

    result = source_timeline.page(
        MemoryStorage().client("api"),
        "novel_sensor",
        WINDOW,
        "missing",
        1,
        None,
        projection=Projection(),
    )
    assert result == {"items": [], "next_cursor": "next"}


@pytest.mark.parametrize("value", ["true", 1, None])
def test_chat_capability_requires_strict_boolean(value):
    with pytest.raises(ValidationError):
        settings("http://storage.invalid", chat_evidence_read=value)


def test_session_advertises_opt_in_without_reading_storage(reader):
    wire, client = reader
    assert client.get("/v1/session").json() == {"test_no_auth": False, "chat_evidence_read": True}
    assert not wire.requests
