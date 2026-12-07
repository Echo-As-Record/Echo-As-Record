import json
import stat

import pytest
from ear_module_sdk import TaskSettings


def test_two_accounts_can_pass_distinct_readonly_files_to_overlapping_jobs(tmp_path):
    common = {"revision": 2, "values": {"batch": 4}}
    claim = {"admin": common, "user": {"revision": 7, "values": {"language": "zh"}}}
    a = TaskSettings.from_claim(claim)
    claim["user"] = {"revision": 3, "values": {"language": "en"}}
    b = TaskSettings.from_claim(claim)
    common["values"]["batch"] = 8
    with a.as_json_file(directory=tmp_path) as first:
        with b.as_json_file(directory=tmp_path) as second:
            assert first != second
            assert json.loads(first.read_text()) == {"language": "zh", "batch": 4}
            assert json.loads(second.read_text()) == {"language": "en", "batch": 4}
            assert stat.S_IMODE(first.stat().st_mode) == 0o400
            assert stat.S_IMODE(first.parent.stat().st_mode) == 0o700
        assert first.exists() and not second.exists()
    assert not first.exists()
    assert (a.system_revision, a.account_revision, b.account_revision) == (2, 7, 3)


def test_conflicting_scopes_do_not_silently_override():
    field = {"revision": 1, "values": {"batch": 1}}
    with pytest.raises(ValueError):
        TaskSettings.from_claim({"admin": field, "user": field})
