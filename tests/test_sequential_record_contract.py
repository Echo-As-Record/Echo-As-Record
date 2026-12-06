"""Check the stored collection envelope without changing feedback's raw contract."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

RECORDS = Path(__file__).resolve().parents[1] / "contracts" / "records"


def load(relative: str) -> dict:
    return json.loads((RECORDS / relative).read_text(encoding="utf-8"))


def validator() -> Draft202012Validator:
    schema = load("sequential-record.schema.json")
    raw = load("raw-record.schema.json")
    Draft202012Validator.check_schema(schema)
    registry = Registry().with_resource(raw["$id"], Resource.from_contents(raw))
    return Draft202012Validator(schema, registry=registry, format_checker=FormatChecker())


def test_complete_sample_and_raw_feedback_are_separate() -> None:
    check = validator()
    check.validate(load("examples/sequential-record.gps-point.valid.json"))
    feedback = load("examples/raw-record.feedback.valid.json")
    assert not check.is_valid(feedback)
    Draft202012Validator(load("raw-record.schema.json")).validate(feedback)


@pytest.mark.parametrize(
    "field", ["collection_channel_id", "preprocessor_id", "preprocessor_version", "display_text"]
)
def test_required_nonblank(field: str) -> None:
    row = load("examples/sequential-record.gps-point.valid.json")
    del row[field]
    check = validator()
    assert not check.is_valid(row)
    row[field] = "  "
    assert not check.is_valid(row)


@pytest.mark.parametrize("field,value", [("source", {}), ("adapter_version", "gps/1")])
def test_legacy_envelope_fields_forbidden(field: str, value: object) -> None:
    row = load("examples/sequential-record.gps-point.valid.json")
    row[field] = value
    assert not validator().is_valid(row)
