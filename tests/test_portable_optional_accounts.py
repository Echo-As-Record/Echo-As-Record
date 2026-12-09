"""Portable account lifecycle with and without the release-installed recording adapter."""

import importlib
import secrets
from pathlib import Path

import pytest
from ear_api import builtins
from ear_api.account_directory import AccountDirectory
from ear_api.config import Settings
from ear_api.dynamic_accounts import DynamicAccounts
from ear_api.upstream import GatewayError

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


@pytest.fixture
def provisioned(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY / "account-runtime"))
    monkeypatch.syspath_prepend(str(DEPLOY))
    import provision_accounts as pa

    control = importlib.import_module("portable.control")

    for name in ("identity", "registry", "resources", "policy", "sockets"):
        (tmp_path / name).mkdir(mode=0o700)
    inv = pa.PortableInventory.model_validate(
        dict(
            instance_id=secrets.token_hex(16),
            account_directory_file=tmp_path / "identity/accounts.json",
            managed_runtime_directory=tmp_path / "registry",
            managed_runtime_resources_directory=tmp_path / "resources",
            policy_root=tmp_path / "policy",
            public_origin="http://127.0.0.1:18186",
            postgres_socket_root=tmp_path / "sockets",
            postgres_admin_dsn="not-connected",
            boundary="native-namespace-v1",
            nats_server_sha256=secrets.token_hex(32),
        )
    )
    directory = AccountDirectory(inv.account_directory_file)
    owner = directory.bootstrap(subject="owner").credential
    subject = "ordinary"
    account = directory.create(owner, subject=subject).credential
    assert directory.request_initialization(account) == "pending"

    class Backend:
        inventory = inv
        token = secrets.token_urlsafe(32)

        def __call__(self, lane, check, *, resume=False):
            check()
            return pa.VerifiedLane(self.token)

    backend = Backend()
    resolver = builtins.provider
    assert resolver("recording_upload") is not None

    def installed(present):
        monkeypatch.setattr(builtins, "provider", resolver if present else lambda _: None)

    def create(present=False):
        installed(present)
        result = pa.reconcile_once(pa.PortableConfig(inv), directory, backend)
        assert result == {subject: "ready"}
        assert directory.runtime_status(subject) == ("active", "ready")
        target = inv.managed_runtime_directory / f"{subject}.json"
        document = pa.read_document(target)
        assert document is not None
        settings = Settings.model_validate(document["account"])

        def registry(portable=True):
            return DynamicAccounts(
                inv.managed_runtime_directory,
                inv.managed_runtime_resources_directory,
                (),
                (),
                shared=settings.model_copy(update={"bindings": ()}),
                portable=portable,
            )

        def restore():
            control._restore(backend, subject)

        return (
            registry,
            restore,
            installed,
            inv.managed_runtime_resources_directory / subject,
            target,
        )

    return create


def _pins(registry):
    lane = registry.view().lanes["ordinary"]
    pins = registry.validate_resources("ordinary", lane, cold=True)
    registry.claim("ordinary", lane)
    assert registry.validate_resources("ordinary", lane, cold=False) == pins
    return pins


def test_portable_deferred_install_then_uninstall_preserves_account_and_pins(provisioned):
    registry, restore, installed, root, descriptor = provisioned()
    before = descriptor.read_bytes()
    spool = root / "spool"
    restore()
    assert not spool.exists() and not registry(portable=False).view().lanes
    deferred = _pins(registry())
    assert len(deferred) == 3
    installed(True)
    with pytest.raises(GatewayError):
        _pins(registry())  # HTTP admission must never create the missing queue.
    assert not spool.exists()
    restore()
    pins = _pins(registry())
    assert len(pins) == 6 and pins[:1] == deferred[:1]
    db = spool / "intake.sqlite3"
    assert db.is_file() and descriptor.read_bytes() == before
    for present in (False, True):
        installed(present)
        restore()
        assert _pins(registry()) == pins and descriptor.read_bytes() == before


@pytest.mark.parametrize("legacy", [False, True])
def test_uninstall_never_allows_missing_initialized_store(provisioned, legacy):
    registry, restore, installed, root, _ = provisioned(legacy)
    installed(True)
    restore()
    pins = _pins(registry())
    installed(False)
    restore()
    assert pins == _pins(registry())
    db = root / "spool/intake.sqlite3"
    db.chmod(0o644)
    with pytest.raises(GatewayError):
        _pins(registry())
    db.unlink()
    for present in (False, True):
        installed(present)
        with pytest.raises(RuntimeError):
            restore()
        with pytest.raises(GatewayError):
            _pins(registry())
        assert not db.exists()


@pytest.mark.parametrize("invalid", ["claim", "spool", "marker", "profile"])
def test_unbound_resources_never_adopted(provisioned, invalid):
    registry, restore, installed, root, _ = provisioned()
    marker = root / "intake.json"
    if invalid == "claim":
        marker.write_bytes(marker.read_bytes().replace(b'"claim":"', b'"claim":"0'))
    elif invalid == "spool":
        (root / "spool").symlink_to(root / "model-profile")
    elif invalid == "marker":
        marker.chmod(0o644)
    else:
        (root / "model-profile").chmod(0o755)
    with pytest.raises(GatewayError):
        _pins(registry())
    installed(True)
    with pytest.raises((RuntimeError, ValueError, GatewayError)):
        restore()
    assert not (root / "spool/intake.sqlite3").exists()


def test_trusted_pass_is_account_bound_and_rechecks_revision_before_admission(
    provisioned, tmp_path
):
    from types import SimpleNamespace

    from ear_api.account_module_controls import AccountModuleControls, ModulePreference
    from ear_api.managed_extensions import load_managed_catalog

    _, _, _, root, _ = provisioned(True)
    modules = importlib.import_module("portable.modules")
    key = "recording_upload"
    subject = root.name
    directory = AccountDirectory(tmp_path / "identity/accounts.json")
    directory.verify_personal_lease(subject)
    catalog = load_managed_catalog(None, ())
    controls = AccountModuleControls(tmp_path / "policy", subject, catalog)
    lane = SimpleNamespace(
        root=root, plan=SimpleNamespace(subject=subject, storage_url="http://127.0.0.1:18186")
    )
    live = (lane,)
    backend = SimpleNamespace(
        sockets=tmp_path / "sockets",
        inventory=SimpleNamespace(policy_root=tmp_path / "policy"),
        live={subject: live},
        publishers={subject: {key: secrets.token_urlsafe(32)}},
    )
    seen = []

    def run(context):
        assert context.subject == subject
        assert context.storage_token not in repr(context)
        if len(seen) == 1:
            # An administrator changed policy during preparation. A stale
            # activation must not become a valid claim, even on the same lane.
            controls.update(
                key, ModulePreference(enabled=False, expected_revision=2), operator=False
            )
            assert not context.admit()
            seen.append("refused")
            return "refused"
        assert context.admit() and not context.admit()
        return "idle"

    adapter = SimpleNamespace(
        validate=lambda _: None, activate=lambda *_: seen.append("activated"), run=run
    )
    item = modules.Installation(key, adapter, {}, None)
    service = modules.ModuleHost(backend, directory, tmp_path, catalog, (item,))
    assert service.invoke(item, subject, live) == "disabled" and not seen
    controls.update(key, ModulePreference(enabled=True, expected_revision=1), operator=False)
    assert service.invoke(item, subject, live) == "refused"
    assert service.invoke(item, subject, live) == "disabled"
    controls.update(key, ModulePreference(enabled=True, expected_revision=3), operator=False)
    assert service.invoke(item, subject, live) == "idle"
    assert seen == ["activated", "refused"]
    assert service.invoke(item, subject, tuple([lane])) == "unavailable"
    with pytest.raises(GatewayError), directory.module_execution_lease("owner"):
        pytest.fail("administrator admitted")


def test_bundled_release_respects_uninstall_and_site_denial(provisioned, tmp_path):
    import json
    from types import SimpleNamespace

    provisioned(True)
    modules = importlib.import_module("portable.modules")
    release = tmp_path / "bundle"
    release.mkdir()
    backend = SimpleNamespace(authorize=lambda item: True)
    assert modules.configure(backend, tmp_path, bundle=release) == ({}, ())
    entry = {
        "accept_new": True,
        "materials": "if_installed",
        "options": {"sha256": "a" * 64, "cuda": False},
    }
    profile = {"version": 1, "modules": {"recording_upload": entry}}
    (release / "module-grants.json").write_text(json.dumps(profile))
    assert not list(modules._release_plan(release, {}, None))
    for source in (None, object()):
        _, (item,) = modules.configure(backend, tmp_path, bundle=release, source=source)
        assert item.source is source
        assert item.options.root == release / "runtimes/recording_upload"
    policy = tmp_path / "module-runtime.json"
    policy.write_text('{"version":1,"modules":{}}')
    policy.chmod(0o600)
    assert not modules.configure(backend, tmp_path, bundle=release)[1]


def test_package_presence_is_not_a_grant(provisioned, tmp_path):
    from dataclasses import replace

    from ear_api.managed_extensions import load_managed_catalog

    provisioned(True)
    modules = importlib.import_module("portable.modules")
    assert modules.configure(None, tmp_path) == ({}, ())
    catalog = load_managed_catalog(None, ())
    key = "recording_upload"
    entry = {"accept_new": True, "options": {}}

    def installed(grant, items=catalog):
        return list(
            modules.installations({"version": 1, "modules": {key: grant}}, items, source=None)
        )

    assert len(installed(entry)) == 1
    assert not installed(entry | {"materials": True})
    assert not installed(entry, {key: replace(catalog[key], external=True)})
    for invalid in (
        {"accept_new": 1},
        {"accept_new": False},
        {"argv": ["untrusted"]},
        {"materials": 1},
    ):
        with pytest.raises(ValueError):
            installed(entry | invalid)
