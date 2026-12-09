"""Synthetic fresh device-free generation: legacy and missing evidence never prove absence."""

import json

import pytest
from ear_api import device_never as d
from ear_api.account_directory import AccountDirectory
from ear_api.device_purge import request_from_api


@pytest.fixture
def site(tmp_path, monkeypatch):
    cfg, directory = tmp_path / "config", tmp_path / "directory"
    for p in (cfg, directory):
        p.mkdir(mode=0o700)
    monkeypatch.setattr(d, "CONFIG", cfg)
    monkeypatch.setattr(d, "DIRECTORY", directory)
    monkeypatch.setattr(d, "_readonly", lambda p: p == cfg)
    monkeypatch.setenv(d.ENV, d.PROFILE)
    monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    for key in (
        "EAR_API_DEVICE_EXCHANGE_CONFIG",
        "EAR_API_DEVICE_SOCKET_CONFIG",
        "EAR_API_DEVICE_MODULE_DIR",
        "EAR_API_DEVICE_REWRITTEN_INGRESS",
    ):
        monkeypatch.delenv(key, raising=False)
    return cfg, directory


def admit(cfg):
    p = cfg / d.ACTIVE
    p.write_bytes((cfg / d.GENESIS).read_bytes())
    p.chmod(0o400)


def test_new_generation_and_host_current_ticket(site):
    cfg, directory = site
    d.initialize(cfg, directory)
    assert not d.enabled() and json.loads(d.genesis(admitted=False))["profile"] == d.PROFILE
    store = AccountDirectory(directory / "accounts.json")
    owner = store.bootstrap(subject="owner").credential
    store.create(owner, subject="alice")
    store.create(owner, subject="bob")
    with store.device_admission("alice", prebound=True) as allowed:
        assert not allowed
    with pytest.raises((ValueError, OSError)):
        d.initialize(cfg, directory)
    admit(cfg)
    assert d.enabled()
    record = store.request_purge(
        owner, subject="alice", expected_revision=1, confirm_subject="alice"
    )
    args = ("alice", "alice", record.revision)
    proof = request_from_api(*args, "capture")["proof"]
    assert request_from_api(*args, "remove", proof) == {"removed": True}
    assert request_from_api(*args, "absent", proof) == {"absent": True}
    for invalid in [
        ("bob", "bob", record.revision),
        ("alice", "bob", record.revision),
        ("alice", "alice", record.revision + 1),
    ]:
        with pytest.raises(ValueError):
            request_from_api(*invalid, "capture")
    with pytest.raises(ValueError):
        request_from_api(*args, "absent", "0" * 64)


@pytest.mark.parametrize(
    "drift",
    [
        "rw",
        "twin",
        "grant",
        "owner-mode",
        "socket",
        "module",
        "generation",
        "wrong-root",
        "unknown-profile",
    ],
)
def test_substitutions_never_open_profile(site, monkeypatch, drift):
    cfg, directory = site
    d.initialize(cfg, directory)
    admit(cfg)
    if drift == "rw":
        monkeypatch.setattr(d, "_readonly", lambda p: False)
    elif drift == "twin":
        (directory / d.TWIN).unlink()
    elif drift == "grant":
        (cfg / d.ACTIVE).unlink()
        (cfg / d.ACTIVE).symlink_to(cfg / d.GENESIS)
    elif drift == "owner-mode":
        (cfg / d.GENESIS).chmod(0o600)
    elif drift == "socket":
        monkeypatch.setenv("EAR_API_DEVICE_SOCKET_CONFIG", "")
    elif drift == "module":
        monkeypatch.setenv("EAR_API_DEVICE_MODULE_DIR", "")
    elif drift == "generation":
        (directory / d.TWIN).chmod(0o600)
        (directory / d.TWIN).write_text("{}")
        (directory / d.TWIN).chmod(0o400)
    elif drift == "wrong-root":
        other = directory.parent / "other"
        other.mkdir(mode=0o700)
        (other / d.TWIN).write_bytes((directory / d.TWIN).read_bytes())
        (other / d.TWIN).chmod(0o400)
        monkeypatch.setattr(d, "DIRECTORY", other)
    elif drift == "unknown-profile":
        monkeypatch.setenv(d.ENV, "typo")
    assert not d.enabled()


def test_legacy_directory_cannot_acquire_genesis(site):
    cfg, directory = site
    AccountDirectory(directory / "accounts.json").bootstrap(subject="owner")
    with pytest.raises(ValueError):
        d.initialize(cfg, directory)
    assert not (cfg / d.GENESIS).exists()
