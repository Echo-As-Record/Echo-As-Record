"""Compatibility source names still refer to the same implementation."""

from ear_adapter.ear_api import AudioChunk
from ear_adapter.source import HttpEarSource
from ear_collect_legacy.source import HttpEarSource as MovedHttpEarSource
from ear_collect_librechat.config import LibreChatConfig as MovedLibreChatConfig
from ear_preprocessing_support.audio_models import AudioChunk as MovedAudioChunk
from librechat_adapter import LibreChatConfig


def test_compatibility_imports_keep_symbol_identity() -> None:
    assert HttpEarSource is MovedHttpEarSource
    assert AudioChunk is MovedAudioChunk
    assert LibreChatConfig is MovedLibreChatConfig
