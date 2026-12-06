"""A delayed context record and a capture batch must agree on the trusted channel."""

from dataclasses import replace

import pytest
from ear_adapter._audio_config import AdapterConfig
from ear_adapter.convert import audio_ref_id, capture_records, context_records
from ear_adapter.testing import AUDIO_FILE, FakeSource, evidence_json
from ear_collect_legacy.ear_api import Capture


def test_direct_and_delayed_context_records_are_channel_scoped() -> None:
    source = FakeSource({"cap-1": evidence_json()})
    evidence = source.read_capture("cap-1")
    [capture] = evidence.of_type("capture", Capture)
    embeddings = {key: source.read_embedding(key) for key in ("run-1-res-1", "run-1-res-3")}
    config = AdapterConfig(collection_channel_id="synthetic:source-a")

    def batch(cfg: AdapterConfig):
        return capture_records(evidence, audio_file=AUDIO_FILE, embeddings=embeddings, config=cfg)

    first = batch(config)
    assert batch(config) == first
    assert all(row.payload["source_system"] == "ear" for row in first)
    second = batch(replace(config, collection_channel_id="synthetic:source-b"))
    assert {row.id for row in first}.isdisjoint(row.id for row in second)
    assert first[0].id == audio_ref_id(capture, config)
    assert all(row.collection_channel_id == config.collection_channel_id for row in first)
    assert all(row.preprocessor_id == "recording" and row.display_text.strip() for row in first)
    assert all(
        row.payload["audio_ref_id"] == first[0].id for row in first if "audio_ref_id" in row.payload
    )
    late = context_records(evidence, capture, config)
    assert late == [row for row in first if row.data_type in {"gps_point", "phone_info"}]
    assert any("精度约 12 米" in row.display_text for row in late)
    assert any("电量 80%" in row.display_text for row in late)
    assert any(row.display_text == "【说话人 S1】合成发言一" for row in first)
    with pytest.raises(ValueError, match="trusted collection channel"):
        batch(AdapterConfig())
