"""Synthetic storage boundary tests. No device, live upload, or external database."""

from datetime import UTC, datetime

import pytest
from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec, NewRawRecord, Source, new_id
from ear_contracts.sequential import NewSequentialRecord, SequentialRecord
from ear_storage.backend import PostgresStorage
from ear_storage.schema import bootstrap, migrate
from ear_storage_client import AppendRaw, Context, InvalidRequest, MemoryStorage, Query
from ear_storage_client.wire import (
    decode_read_result,
    decode_request,
    encode_read_result,
    encode_request,
)
from pydantic import ValidationError

WHEN = datetime(2026, 1, 1, tzinfo=UTC)


def make(channel: str, *, version: str = "1", kind: str = "gps_point") -> NewSequentialRecord:
    return NewSequentialRecord(
        id=new_id(),
        data_type=kind,
        event_start=WHEN,
        event_end=WHEN,
        collection_channel_id=channel,
        preprocessor_id="synthetic",
        preprocessor_version=version,
        dedup_key="local-1",
        payload={"accuracy_m": 3},
        display_text="定位：精度 3 米。",
    )


def exercise(client) -> None:
    a, b = make("a"), make("b")
    context = Context.system()
    first = client.write([AppendRaw(a), AppendRaw(b)], context).check()
    assert [item.outcome for item in first.results] == ["written", "written"]
    assert len(first.events) == 2
    again = client.write([AppendRaw(make("a")), AppendRaw(make("b"))], context).check()
    assert [(r.outcome, r.id) for r in again.results] == [
        ("deduplicated", a.id),
        ("deduplicated", b.id),
    ]
    assert not again.events
    assert (
        client.write([AppendRaw(make("a", version="2"))], context).check()[0].outcome == "written"
    )
    assert client.count(Query("gps_point")) == 3
    assert client.count(Query("gps_point", collection_channel_id="b")) == 1
    (row,) = client.query(Query("gps_point", collection_channel_id="b", limit=1)).items
    assert isinstance(row, SequentialRecord) and row.display_text == b.display_text
    assert row.id == b.id and client.get(row.id) == row and client.get_version(row.id, 1) == row
    assert set(client.get_many([a.id, b.id])) == {a.id, b.id}
    other_processor = make("a").model_copy(update={"preprocessor_id": "synthetic-other"})
    assert client.write([AppendRaw(other_processor)], context).check()[0].outcome == "written"
    other_type = make("a", kind="phone_info")
    assert client.write([AppendRaw(other_type)], context).check()[0].outcome == "written"
    assert client.count(Query("gps_point")) == 4
    assert client.count(Query("phone_info")) == 1
    assert not {"source", "adapter_version"}.intersection(row.model_dump())
    direct = NewRawRecord(
        id=new_id(),
        data_type="gps_point",
        event_start=WHEN,
        event_end=WHEN,
        source=Source(device="n/a", channel="api", user="synthetic"),
        adapter_version="n/a",
        dedup_key="invalid",
        payload={},
    )
    with pytest.raises(InvalidRequest):
        client.write([AppendRaw(direct)], context)
    assert client.count(Query("gps_point")) == 4


def test_feedback_stays_direct() -> None:
    client = MemoryStorage().client("api")
    direct = NewRawRecord(
        id=new_id(),
        data_type="feedback",
        event_start=WHEN,
        event_end=WHEN,
        source=Source(device="synthetic", channel="api", user="test"),
        adapter_version="api-feedback/1",
        dedup_key="feedback-1",
        payload={"kind": "test"},
    )
    assert client.write([AppendRaw(direct)], Context.system()).check()[0].outcome == "written"
    assert client.count(Query("feedback", source_user="test")) == 1
    with pytest.raises(InvalidRequest):
        client.write([AppendRaw(make("test", kind="feedback"))], Context.system())


def test_sequential_memory_and_wire() -> None:
    client = MemoryStorage().client("adapter")
    exercise(client)
    record = make("test")
    ops, _ = decode_request(encode_request([AppendRaw(record)], Context.system()))
    assert ops == (AppendRaw(record),)
    page = client.query(Query("gps_point"))
    assert decode_read_result("query", encode_read_result("query", page)) == page


def test_sequential_postgres(pg_dsn) -> None:
    migrate(pg_dsn)
    bootstrap(pg_dsn)
    exercise(PostgresStorage(pg_dsn).client("adapter"))


@pytest.mark.parametrize(
    "field", ["collection_channel_id", "preprocessor_id", "preprocessor_version", "display_text"]
)
def test_reject_missing_or_blank(field: str) -> None:
    fields = make("test").model_dump()
    del fields[field]
    with pytest.raises(ValidationError):
        NewSequentialRecord.model_validate(fields)
    fields[field] = "  "
    with pytest.raises(ValidationError):
        NewSequentialRecord.model_validate(fields)


@pytest.mark.parametrize("field,value", [("event_start", 0), ("ingested_at", 0), ("version", True)])
def test_stored_envelope_rejects_coercion(field: str, value: object) -> None:
    body = make("test").model_dump(mode="json") | {"version": 1, "ingested_at": WHEN}
    body[field] = value
    with pytest.raises(ValidationError):
        SequentialRecord.model_validate(body)


def test_custom_type_registration_and_roundtrip() -> None:
    custom = DataTypeSpec(
        "synthetic_custom", "raw_record", "synthetic_module", is_sequential_record=True
    )
    assert DataTypeSpec.from_json(custom.name, custom.to_json()) == custom
    from ear_storage.management_input import ManagementInput

    registration = ManagementInput.model_validate(
        {
            "request_id": new_id(),
            "module": "synthetic",
            "action": "register_plugin",
            "types": [{"name": custom.name, "kind": "raw_record", "is_sequential_record": True}],
        }
    )
    assert registration.types[0].spec(registration.module).is_sequential_record
    assert registration.payload()["types"][0]["is_sequential_record"] is True
    registry = DEFAULT_REGISTRY.extend(custom)
    client = MemoryStorage(registry).client(custom.writer)
    row = make("channel-a", kind=custom.name)
    client.write([AppendRaw(row)], Context.system()).check()
    stored = client.get(row.id)
    assert isinstance(stored, SequentialRecord) and stored.display_text == row.display_text
    assert "is_sequential_record" not in registry.get("feedback").to_json()
    with pytest.raises(ValueError):
        DataTypeSpec("invalid", "semantic", "synthetic_module", is_sequential_record=True)
