"""Run the module's standalone UI tests from normal pytest discovery."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_transcript_editor() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js required for the transcript editor tests")
    script = Path(__file__).with_name("transcript-edit.test.js")
    subprocess.run([node, "--test", str(script)], check=True, timeout=30)
