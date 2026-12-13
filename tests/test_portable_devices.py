"""Public regression coverage without importing a private SDK or opening any network."""

import importlib
import json
import stat
from pathlib import Path

import pytest
from ear_api.directory_primitives import GatewayError
from ear_device_exchange import runtime

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


@pytest.fixture
def devices(monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY))
    return importlib.import_module("portable.devices")


def test_activation_requires_core_and_separates_intent_from_ack(tmp_path, devices):
    state = tmp_path / "devices"
    cfg = state / "control/worker.json"
    assert runtime._activation(cfg) is None
    leases = set()
    tokens = set()
    for revision in range(2):
        with devices.attach(
            tmp_path, tmp_path, "https://ear.example.test", compose=True, bind="0.0.0.0:0"
        ) as binding:
            assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
            cfg_data = json.loads(cfg.read_bytes())
            assert cfg_data["origin"] == "https://ear.example.test"
            assert cfg_data["directory_file"] == "/state/data/identity/accounts.json"
            tokens.add(cfg_data["bearer"])
            leases.add(runtime._activation(cfg))
            manager = binding["portable_controller"]
            assert manager.intent.path.parent == state / "control"
            assert manager.receipt.path.parent == state / "rpc"
            initial = manager.apply(None)
            assert initial["enabled"] is bool(revision) and initial["revision"] == revision
            if not revision:
                assert initial["observed"] is None
                manager.apply({"action": "enable", "revision": 0})
                with pytest.raises(GatewayError):
                    manager.apply({"action": "restart", "revision": 0})
                devices._save(manager.receipt, {"enabled": True, "revision": 1})
            assert manager.apply(None)["observed"] == {"enabled": True, "revision": 1}
        assert runtime._activation(cfg) is None
    assert None not in leases and len(leases) == len(tokens) == 2


def test_unsafe_device_paths_are_rejected(tmp_path, devices):
    (tmp_path / "devices").symlink_to(tmp_path)
    with (
        pytest.raises((OSError, ValueError)),
        devices.attach(
            tmp_path, tmp_path, "https://ear.example.test", compose=True, bind="127.0.0.1:0"
        ),
    ):
        pytest.fail("accepted aliased device state")
    assert not (tmp_path / "control").exists()


@pytest.mark.parametrize(
    "value",
    [
        "localhost:55",
        "[::]:65536",
        "[::%x]:3",
        "127.0.0.1:0080",
        "0.0.0.0:-1",
        "*:0",
        "127.0.0.1:１２",
        42,
    ],
)
def test_device_bind_must_be_a_canonical_socket_address(devices, value):
    with pytest.raises(ValueError):
        devices.validate_bind(value)


def test_native_configuration_and_worker_boundary(tmp_path, devices, monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY / "portable/native"))
    site_config = importlib.import_module("site_config")

    cfg = tmp_path / "config.toml"
    cfg.write_text('[devices]\nbind = "[::1]:32988"\n')
    cfg.chmod(0o600)
    assert site_config.load({"HOME": str(tmp_path)}, cfg, None, None).device_bind == "[::1]:32988"
    cfg.write_text('[devices]\nbind = "https://example.test"\n')
    with pytest.raises(site_config.ConfigError):
        site_config.load({"HOME": str(tmp_path)}, cfg, None, None)
    monkeypatch.setattr(devices.subprocess, "Popen", lambda args, **kwargs: (args, kwargs))
    bundle, data = tmp_path / "release", tmp_path / "data"
    args, options = devices._native(bundle, data)
    assert args[-3:] == ["ear_device_exchange.runtime", "/state/data", "--native"]
    assert options["env"] == {} and "--die-with-parent" in args and "--unshare-pid" in args
    mounts = {x: args[i - 1] for i, x in enumerate(args) if x.startswith(str(data) + "/")}
    assert mounts == {
        str(data / name): mode
        for mode, names in [
            ("--ro-bind", ["identity", "devices/control"]),
            ("--bind", ["devices/rpc", "devices/materials", "devices/state"]),
        ]
        for name in names
    }


def test_audio_routing_is_scoped_to_a_private_activation(tmp_path, devices):
    from ear_device_exchange.registry import ExchangeError
    from ear_device_exchange.worker import WorkerConfig, _audio_route
    from pydantic import SecretStr

    calls = []
    targets = {"alice": "audio_both", "bob": "originals"}

    def lookup(subject):
        calls.append(subject)
        return targets[subject]

    data = tmp_path / ("d" * 105)
    data.mkdir(mode=0o700)
    root = data / "devices"

    def attach():
        return devices.attach(
            tmp_path,
            data,
            "https://ear.example.test",
            compose=True,
            bind="0.0.0.0:0",
            audio_route=lookup,
        )

    with attach():
        activation = WorkerConfig.model_validate_json((root / "control/worker.json").read_bytes())
        assert activation.audio_socket is not None
        assert activation.socket_path == devices.SOCKET
        cfg = activation.model_copy(update={"socket_path": root / "rpc/device.sock"})
        endpoint = root / "rpc" / activation.audio_socket
        assert endpoint.is_socket() and stat.S_IMODE(endpoint.stat().st_mode) == 0o600
        with pytest.raises(ExchangeError, match="unavailable"):
            _audio_route(cfg.model_copy(update={"bearer": SecretStr("x" * 43)}), "alice")
        with pytest.raises(ExchangeError, match="unavailable"):
            _audio_route(cfg, "../other")
        assert not calls
        for target in ("audio_both", "audio_speech", "speech", "audio_ambient"):
            targets["alice"] = target
            assert _audio_route(cfg, "alice") == target
        assert _audio_route(cfg, "bob") == "originals"
        targets["alice"] = "unregistered"
        for subject in ("alice", "absent"):
            with pytest.raises(ExchangeError, match="unavailable"):
                _audio_route(cfg, subject)
        assert _audio_route(cfg, "bob") == "originals"
    assert not endpoint.exists()
    with attach(), pytest.raises(ExchangeError, match="unavailable"):
        _audio_route(cfg, "bob")
