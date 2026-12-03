"""LibreChat preprocessing uses its own collector and the shared publisher."""

import subprocess
import sys


def test_adapter_import_does_not_load_legacy_or_recording_preprocessors() -> None:
    code = """
import sys
from ear_collect_librechat.config import LibreChatConfig as SourceConfig
from ear_preprocessing_support.publish import append_capture_batch
from librechat_adapter import LibreChatConfig
from librechat_adapter.engine import append_capture_batch as adapter_append
assert LibreChatConfig is SourceConfig and adapter_append is append_capture_batch
assert not {'ear_adapter', 'ear_collect_legacy', 'geo_adapter'} & set(sys.modules)
"""
    subprocess.run([sys.executable, "-c", code], check=True)
