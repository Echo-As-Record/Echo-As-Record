"""Real synthetic account directory + host marker transitions. No Docker authority."""

import json

import pytest
from ear_api import device_lifecycle_migration as migration
from ear_api import device_never as d
from ear_api import device_purge
from ear_api.account_directory import AccountDirectory
from ear_api.device_socket import SocketExchangeError
from fastapi.testclient import TestClient

from .test_device_never import admit
from .test_device_never import site as site
from .test_external_https_origin import PUBLIC, enable_external
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import auth


def managed_env(monkeypatch, cfg, directory):
    monkeypatch.setattr(d, "CONFIG", cfg)
    monkeypatch.setattr(d, "DIRECTORY", directory)
    monkeypatch.setattr(d, "MODULE", cfg.parent / "module")
    monkeypatch.setattr(d, "SOCKET", cfg.parent / "worker.sock")
    monkeypatch.setattr(device_purge, "_API_DIRECTORY", directory)
    monkeypatch.setattr(d, "_readonly", lambda path: path == cfg)
    monkeypatch.setenv(d.ENV, d.MANAGED)
    monkeypatch.setenv("EAR_API_ACCOUNT_PURGE", "1")
    monkeypatch.setenv("EAR_API_DEVICE_MODULE_DIR", str(d.MODULE))
    monkeypatch.setenv("EAR_API_DEVICE_SOCKET_CONFIG", str(cfg / d.CLIENT))
    client = cfg / d.CLIENT
    client.write_text(json.dumps({"socket_path": str(d.SOCKET), "bearer": "s" * 43}))
    client.chmod(0o600)


def populated(site):
    cfg, directory = site
    d.initialize(cfg, directory)
    admit(cfg)
    old = json.loads(d.genesis(admitted=True))["generation"]
    store = AccountDirectory(directory / "accounts.json")
    owner = store.bootstrap(subject="owner").credential
    ada = store.create(owner, subject="ada").credential
    store.request_initialization(ada)
    assert store.finish_initialization("ada", ready=True)
    return old, store, owner


@pytest.mark.parametrize("completed", [None, False, True])
def test_migration_does_not_consume_or_reopen_tickets(site, completed):
    cfg, directory = site
    old, store, owner = populated(site)
    store.create(owner, subject="gone")
    rec = store.request_purge(owner, subject="gone", confirm_subject="gone", expected_revision=1)
    if completed is not None:
        assert store.finish_purge(
            "gone", physical="gone", expected_revision=rec.revision, success=completed
        )
    records = {p: p.read_bytes() for p in directory.glob("accounts.json*")}
    if completed:
        d.migrate(cfg, directory, old_generation=old, new_generation="a" * 64)
        assert not (cfg / d.ACTIVE).exists()
    else:
        with pytest.raises(ValueError, match="unresolved purge ticket"):
            d.migrate(cfg, directory, old_generation=old, new_generation="a" * 64)
        assert d.enabled()  # no mutation at all
    assert all(p.read_bytes() == data for p, data in records.items())


@pytest.mark.parametrize("boundary", ["first", "second", "done"])
def test_interrupted_migration_has_no_absence_authority(site, monkeypatch, boundary):
    cfg, directory = site
    old, store, _ = populated(site)
    new = "c" * 64
    replace = migration._replace

    def stop(fd, name, data):
        if boundary == "second" and name == d.GENESIS:
            raise RuntimeError("stop")
        replace(fd, name, data)
        if boundary == "first" or name == d.GENESIS:
            raise RuntimeError("stop")

    with monkeypatch.context() as m:
        m.setattr(migration, "_replace", stop)
        with pytest.raises(RuntimeError, match="stop"):
            d.migrate(cfg, directory, old_generation=old, new_generation=new)
    assert not d.enabled()  # neither old API nor new API may declare purge complete
    with store.device_admission("ada", prebound=False) as allowed:
        assert not allowed
    with pytest.raises(ValueError):
        d.migrate(cfg, directory, old_generation=old, new_generation="b" * 64)
    d.migrate(cfg, directory, old_generation=old, new_generation=new)
    with pytest.raises(ValueError):
        d.migrate(cfg, directory, old_generation=new, new_generation=old)
    managed_env(monkeypatch, cfg, directory)
    assert json.loads(d.genesis(admitted=False))["generation"] == new
    assert not d.enabled()
    admit(cfg)
    assert d.enabled()
    for expected in (new, old, None):
        with store.device_admission("ada", prebound=False, device_generation=expected) as allowed:
            assert allowed is (expected == new)
    with store.device_admission("ada", prebound=True, device_generation=new) as allowed:
        assert not allowed
    (directory / d.TWIN).unlink()
    with store.device_admission("ada", prebound=False, device_generation=new) as allowed:
        assert not allowed
    assert not d.enabled()


def test_offline_worker_and_stale_never_proof_cannot_ack(site, monkeypatch):
    cfg, directory = site
    old, store, owner = populated(site)
    d.migrate(cfg, directory, old_generation=old, new_generation="d" * 64)
    managed_env(monkeypatch, cfg, directory)
    admit(cfg)
    rev = store.read_account(owner, subject="ada").revision
    rec = store.request_purge(owner, subject="ada", expected_revision=rev, confirm_subject="ada")
    args = ("ada", "ada", rec.revision)
    for op in ("capture", "remove", "absent"):
        proof = None if op == "capture" else "0" * 64
        with pytest.raises(ValueError):
            d.result(*args, op, proof)
        with pytest.raises(SocketExchangeError, match="unavailable"):
            device_purge.request_from_api(*args, op, proof)
    assert store.purge_pending(*args)
    with store.device_admission("ada", prebound=False, device_generation="d" * 64) as allowed:
        assert not allowed


def test_admitted_combined_profile_web_before_after_seal(fresh_env, tmp_path, monkeypatch):
    enable_external(fresh_env)
    cfg = tmp_path / "cfg"
    cfg.mkdir(mode=0o700)
    directory = tmp_path / "new-directory"
    directory.mkdir(mode=0o700)
    d.initialize(cfg, directory, profile=d.MANAGED)
    store = AccountDirectory(directory / "accounts.json")
    key = store.bootstrap(subject="operator").credential.get_secret_value()
    fresh_env.config["account_directory_file"] = directory / "accounts.json"
    managed_env(monkeypatch, cfg, directory)
    d.MODULE.mkdir(mode=0o700)
    with TestClient(fresh_env.app(), base_url=PUBLIC) as web:

        def enabled():
            response = web.get("/v1/settings/accounts", headers=auth(key))
            assert response.status_code == 200
            return response.json().get("purge_enabled", False)

        assert enabled() is False
        admit(cfg)
        assert enabled() is True
        with monkeypatch.context() as m:
            m.setenv("EAR_API_DEVICE_REWRITTEN_INGRESS", "1")
            assert enabled() is False
            with pytest.raises(ValueError):
                fresh_env.app()
        (cfg / d.ACTIVE).unlink()
        assert enabled() is False
    (cfg / d.CLIENT).write_text(json.dumps({"socket_path": "/other/rpc.sock", "bearer": "s" * 43}))
    with pytest.raises(ValueError, match="unexpected device RPC endpoint"):
        fresh_env.app()
