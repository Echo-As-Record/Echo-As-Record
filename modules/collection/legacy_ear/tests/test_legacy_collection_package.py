"""The legacy source uses shared primitives, not a recording preprocessor."""

import subprocess
import sys


def test_collection_import_uses_shared_audio_types_without_loading_preprocessors() -> None:
    code = """
import sys
from ear_collect_legacy.ear_api import AudioChunk
from ear_collect_legacy.source import HttpEarSource
from ear_preprocessing_support.audio_models import AudioChunk as SharedAudioChunk
assert AudioChunk is SharedAudioChunk and callable(HttpEarSource)
assert not {'ear_adapter', 'librechat_adapter', 'ear_collect_librechat',
            'ear_preprocessing_support.publish'} & set(sys.modules)
"""
    subprocess.run([sys.executable, "-c", code], check=True)
