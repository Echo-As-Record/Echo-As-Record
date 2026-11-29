"""Evidence input never accepts caller authority or coercions."""

import pytest
from ear_contracts import DEFAULT_REGISTRY, DataTypeSpec
from ear_contracts.optional_sources import source_evidence_registry
from ear_contracts.source_evidence import SOURCE_EVIDENCE, EvidenceSubmission
from pydantic import ValidationError

POINT = "2026-11-22T01:00:00Z"
BODY = {
    "source_id": "synthetic",
    "event_start": POINT,
    "event_end": POINT,
    "kind": "text",
    "text": "test",
}


def test_default_and_typed_opt_in():
    item = EvidenceSubmission.model_validate(BODY)
    assert item.revision == 1
    assert item.payload().model_dump() == {
        "source_id": "synthetic",
        "revision": 1,
        "kind": "text",
        "text": "test",
    }
    assert item.event_start == item.event_end
    assert item.model_dump(mode="json")["event_start"] == POINT
    assert SOURCE_EVIDENCE not in DEFAULT_REGISTRY
    reg = source_evidence_registry()
    assert reg.core_types == {SOURCE_EVIDENCE}
    spec = reg.get(SOURCE_EVIDENCE)
    assert (spec.kind, spec.writer, spec.supports_reevaluation) == ("raw_record", "storage", False)
    with pytest.raises(ValueError, match="reserved"):
        DataTypeSpec(SOURCE_EVIDENCE, "raw_record", "adapter")


@pytest.mark.parametrize(
    "change",
    [
        {"source_id": 12},
        {"source_id": " "},
        {"text": ""},
        {"text": "\t\n"},
        {"text": "x" * 64_001},
        {"source_id": b"bytes"},
        {"text": False},
        {"text": "\x00"},
        {"revision": True},
        {"revision": "1"},
        {"revision": 1.0},
        {"revision": 0},
        {"event_start": 1795309200},
        {"event_start": "2026-11-22T01:00:00+00:00"},
        {"event_end": "2026-11-22T00:00:00Z"},
        {"event_end": "2026-11-22T01:00:00.0000001Z"},
        {"kind": "other"},
        {"channel": "legacy_ear"},
        {"ingested_at": POINT},
    ],
)
def test_strict_body(change):
    with pytest.raises(ValidationError):
        EvidenceSubmission.model_validate(BODY | change)
