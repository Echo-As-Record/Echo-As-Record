"""Compatibility source names still refer to the same implementation."""

from ear_adapter.ear_api import AudioChunk
from ear_adapter.source import HttpEarSource
from ear_collection._shared.audio_models import AudioChunk as MovedAudioChunk
from ear_collection.legacy_ear.source import HttpEarSource as MovedHttpEarSource
from ear_collection.librechat.config import LibreChatConfig as MovedLibreChatConfig
from librechat_adapter import LibreChatConfig


def test_compatibility_imports_keep_symbol_identity() -> None:
    assert HttpEarSource is MovedHttpEarSource
    assert AudioChunk is MovedAudioChunk
    assert LibreChatConfig is MovedLibreChatConfig
