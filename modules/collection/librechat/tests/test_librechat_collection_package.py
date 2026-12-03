"""LibreChat collection can load without the preprocessing or legacy packages."""

import subprocess
import sys


def test_collection_import_does_not_load_preprocessing_or_legacy() -> None:
    code = """
import sys
from ear_collect_librechat.sources import CommandSource, FileSource
from ear_collect_librechat.wire import parse_frame
assert callable(CommandSource) and callable(FileSource) and callable(parse_frame)
assert not {'librechat_adapter', 'ear_adapter', 'ear_collect_legacy',
            'ear_preprocessing_support'} & set(sys.modules)
"""
    subprocess.run([sys.executable, "-c", code], check=True)
