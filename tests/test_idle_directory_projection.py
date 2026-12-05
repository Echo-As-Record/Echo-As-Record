"""The warm read-only probe must see current store state without replay or side effects."""

from pathlib import Path

from ear_api.account_directory import AccountDirectory
from ear_api.directory_probe import probe_listing, probe_status


def test_projection_never_retains_lifecycle_or_credential(tmp_path: Path):
    path = tmp_path / "accounts.json"
    store = AccountDirectory(path)
    owner = store.bootstrap(subject="owner").credential
    key = store.create(owner, subject="first").credential
    other = store.create(owner, subject="second").credential
    assert probe_status(path, "first") == {
        "v": 1,
        "op": "runtime_status",
        "result": ["active", "uninitialized"],
    }
    assert store.request_initialization(key) == "pending"
    assert probe_status(path, "first")["result"] == ["active", "pending"]
    assert probe_listing(path, "pending_initializations")["result"] == ("first",)
    assert probe_listing(path, "snapshot")["result"] == [
        ("owner", "active", "uninitialized"),
        ("first", "active", "pending"),
        ("second", "active", "uninitialized"),
    ]
    assert probe_listing(path, "finish_initialization") == {"v": 1, "error": "invalid"}
    assert store.initialization(other) == "uninitialized"
    store.disable(owner, subject="first", expected_revision=1)
    assert probe_status(path, "first")["result"] == ["disabled", "pending"]
    assert probe_status(path, "absent") == {"v": 1, "error": "not_found"}
    assert probe_status(path, "../first") == {"v": 1, "error": "invalid"}
    assert probe_status(path, key.get_secret_value()) == {"v": 1, "error": "invalid"}
    path.chmod(0o644)
    assert probe_status(path, "second") == {"v": 1, "error": "unavailable"}
