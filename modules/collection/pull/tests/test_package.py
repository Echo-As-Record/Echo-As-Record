"""Server collection sources can be imported without the preprocessing package."""

import subprocess
import sys


def test_source_transports_are_independent() -> None:
    code = """
import sys
from ear_collection.legacy_ear.source import HttpEarSource
from ear_collection.librechat.sources import CommandSource
assert HttpEarSource and CommandSource
assert 'ear_adapter' not in sys.modules and 'librechat_adapter' not in sys.modules
"""
    subprocess.run([sys.executable, "-c", code], check=True)
