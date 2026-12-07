"""Raw append/query envelope codec shared by wire, in-memory and SQL backends."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ear_contracts import DataTypeSpec, NewRawRecord, RawRecord
from ear_contracts.sequential import NewSequentialRecord, SequentialRecord

from ear_storage_client.errors import InvalidRequest

RawInput = NewRawRecord | NewSequentialRecord
RawItem = RawRecord | SequentialRecord
DirectKey = tuple[str, str, str]
SequentialKey = tuple[str, str, str, str, str]
RawKey = DirectKey | SequentialKey

_SEQUENTIAL_FIELDS = frozenset(
    {"collection_channel_id", "preprocessor_id", "preprocessor_version", "display_text"}
)


def decode_input(body: Mapping[str, Any]) -> RawInput:
    """Write models reject unknown fields; malformed mixed shapes cannot fall back."""
    if not isinstance(body, Mapping):
        raise ValueError("raw append requires an object")
    model = NewSequentialRecord if _SEQUENTIAL_FIELDS.intersection(body) else NewRawRecord
    # This is the wire boundary. Preserve JSON-mode validation of timestamps
    # and strict nested payload fields; callers parsed a finite JSON object.
    return model.model_validate_json(json.dumps(dict(body), allow_nan=False))


def decode_stored(body: Mapping[str, Any]) -> RawItem:
    if not isinstance(body, Mapping):
        raise ValueError("raw read requires an object")
    model = SequentialRecord if _SEQUENTIAL_FIELDS.intersection(body) else RawRecord
    return model.model_validate(body)


def decode_stored_json(text: str) -> RawItem:
    return decode_stored(json.loads(text))


def require_envelope(spec: DataTypeSpec, record: RawInput) -> None:
    if spec.kind != "raw_record" or spec.name != record.data_type:
        raise InvalidRequest("invalid raw record type")
    if spec.is_sequential_record != isinstance(record, NewSequentialRecord):
        raise InvalidRequest("record envelope does not match registered type")
    if isinstance(record, SequentialRecord):
        raise InvalidRequest("cannot append an already stored record")


def raw_key(record: RawInput | RawItem) -> RawKey:
    if isinstance(record, NewSequentialRecord):
        return record.dedup_identity()
    return record.data_type, record.adapter_version, record.dedup_key


def materialize(record: RawInput, *, now: datetime, payload: dict[str, Any]) -> RawItem:
    """Caller validated type/ownership and normalized JSON inside its batch transaction."""
    fields = record.model_dump()
    fields.update(payload=payload, version=1, ingested_at=now)
    try:
        return decode_stored(fields)
    except ValueError:
        # Preserve the batch error contract without echoing payload text.
        raise InvalidRequest("invalid raw record envelope") from None
