"""Build the public recording envelope from one authenticated spool claim."""

from __future__ import annotations

from dataclasses import replace
from typing import BinaryIO

from ear_contracts.sequential import NewSequentialRecord

from ear_adapter._audio_config import AdapterConfig
from ear_adapter.native_channels import CaptureInput
from ear_adapter.native_pipeline import RecognitionProvider, _prepare_native_rows
from ear_adapter.recording_envelope import channel_token, recording_rows


def prepare_spool_records(
    capture: CaptureInput,
    audio: BinaryIO,
    *,
    collection_channel_id: str,
    provider: RecognitionProvider,
    config: AdapterConfig,
) -> list[NewSequentialRecord]:
    """Only intake's verified channel may namespace IDs; never infer it from capture metadata.

    The shared audio projection precomputes IDs and cross-references from native_input_key.
    Use its fixed spool namespace, with the verified channel as its variable component, before
    computing *any* IDs. Only the new envelopes leave this producer.
    """
    if capture.device_id != channel_token(collection_channel_id):
        raise ValueError("native descriptor channel mismatch")
    rows = _prepare_native_rows(
        capture,
        audio,
        provider=provider,
        config=replace(
            config, channel="recording_intake", user="default", collection_channel_id=None
        ),
    )
    return recording_rows(rows, collection_channel_id, producer="ear-native")
