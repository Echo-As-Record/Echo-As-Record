"""Native recognition and publication do not load other preprocessing stacks."""

import subprocess
import sys


def test_recording_imports_keep_independent_preprocessors_unloaded():
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
# This release must work even when no retired collection wheel is installed.
sys.modules['ear_collect_legacy'] = None
from ear_adapter.native_pipeline import prepare_native_records
from ear_adapter.runtime import Ingested
from ear_adapter.recording_intake import RecordingIntake
from ear_adapter.result_view import recording_result
from ear_recording_attribution.voice_matching import match_voice
assert prepare_native_records and Ingested and RecordingIntake and recording_result and match_voice
other_lanes = {"geo_adapter", "ear_location_attribution", "librechat_adapter"}
assert not other_lanes & set(sys.modules)
""",
        ],
        check=True,
    )
