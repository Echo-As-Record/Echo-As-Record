"""Recording uses legacy source contracts and shared primitives directly."""

import subprocess
import sys


def test_recording_imports_keep_independent_preprocessors_unloaded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from ear_adapter.recording_intake import RecordingIntake
from ear_adapter.result_view import recording_result
from ear_recording_attribution.voice_matching import match_voice
assert RecordingIntake and recording_result and match_voice
other_lanes = {"geo_adapter", "ear_location_attribution", "librechat_adapter", "ear_attribution"}
assert not other_lanes & set(sys.modules)
""",
        ],
        check=True,
    )
