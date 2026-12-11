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


def test_historical_observations_still_validate() -> None:
    rows = json.loads((Path(__file__).parent / "fixtures/observations.json").read_bytes())
    check = validator()
    for row in rows:
        check.validate(dict(row, version=1, ingested_at=row["event_end"]))


@pytest.mark.parametrize(
    "example,field,value",
    [
        ("audio-ref", "file_ref", {"path": "../a.wav", "sha256": "a" * 64, "size": 1}),
        ("local-speaker", "audio_ref_id", "job-1"),
        ("transcript-segment", "overlap", "false"),
        ("transcript-segment", "text", " "),
        ("voiceprint", "transcript_segment_ids", []),
        ("ambient-sound", "taxonomy", None),
        ("gps-point", "latitude", 91),
        ("gps-point", "longitude", -181),
        ("gps-point", "accuracy_m", -1),
        ("gps-point", "sampled_at", "2026-10-29T06:06:00-00:00"),
        ("phone-snapshot", "state", {"battery_percent": 101}),
        (
            "phone-event",
            "details",
            {"kind": "boolean", "field": "lock", "before": 1, "after": False},
        ),
    ],
)
def test_reject_malformed_payload(example: str, field: str, value: object) -> None:
    row = load(f"examples/sequential-record.{example}.valid.json")
    row["payload"][field] = value
    assert not validator().is_valid(row)


def test_manual_gps_preserves_offset_and_requires_sample_time() -> None:
    row = load("examples/sequential-record.gps-point.valid.json")
    row.update(preprocessor_id="location-upload", preprocessor_version="1")
    row["payload"].update(sampled_at="2026-10-29T14:06:00+08:00", accuracy_m=None)
    check = validator()
    check.validate(row)
    del row["payload"]["sampled_at"]
    assert not check.is_valid(row)


def test_no_voiceprint_is_explicit_and_extensions_are_preserved() -> None:
    row = load("examples/sequential-record.transcript-segment.valid.json")
    row["payload"].update(language=None, voiceprint_id=None, extension={})
    check = validator()
    check.validate(row)
    del row["payload"]["voiceprint_id"]
    assert not check.is_valid(row)


def test_linked_recording_examples() -> None:
    audio, speaker, text, voice, sound = (
        load(f"examples/sequential-record.{name}.valid.json")
        for name in (
            "audio-ref",
            "local-speaker",
            "transcript-segment",
            "voiceprint",
            "ambient-sound",
        )
    )
    for row in (speaker, text, voice, sound):
        assert row["payload"]["audio_ref_id"] == audio["id"]
        assert row["collection_channel_id"] == audio["collection_channel_id"]
    assert text["payload"]["local_speaker_id"] == speaker["id"]
    assert voice["payload"]["local_speaker_id"] == speaker["id"]
    assert text["payload"]["voiceprint_id"] == voice["id"]
    assert text["id"] in voice["payload"]["transcript_segment_ids"]
    embedding = voice["payload"]["embedding"]
    assert embedding["shape"] == [len(embedding["values"])]


@pytest.mark.parametrize("values", [[0, 0, 0], ["0.1", 0.2, 0.3], []])
def test_reject_invalid_voice_vectors(values: list) -> None:
    row = load("examples/sequential-record.voiceprint.valid.json")
    row["payload"]["embedding"]["values"] = values
    assert not validator().is_valid(row)
