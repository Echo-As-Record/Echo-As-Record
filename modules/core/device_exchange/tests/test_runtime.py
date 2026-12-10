"""Exercise the module's control loop with real protected files and no network."""

import fcntl
import json
import os
import subprocess
import sys
import threading
from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock

import pytest
from ear_api.device_module import DeviceModule
from ear_api.device_socket import SocketExchangeError
from ear_api.private_settings import PrivateSettingsFile
from ear_device_exchange import runtime


@pytest.fixture
def control(tmp_path, monkeypatch):
    (tmp_path / "control").mkdir(mode=0o700)
    (tmp_path / "rpc").mkdir(mode=0o700)
    monkeypatch.setattr(runtime, "ROOT", tmp_path)
    monkeypatch.setattr(runtime, "CONFIG", tmp_path / "control/worker.json")
    monkeypatch.setattr(runtime, "SOCKET", tmp_path / "rpc/device.sock")
    manager = DeviceModule(str(tmp_path / "control"), receipt_directory=tmp_path / "rpc")
    with ExitStack() as stack:

        def activate():
            cfg = PrivateSettingsFile(runtime.CONFIG, 4096, "unavailable")
            with cfg.locked(write=True) as fd:
                cfg.write(fd, json.dumps({"bearer": os.urandom(24).hex()}).encode())
            lease = stack.enter_context(runtime.CONFIG.open("rb"))
            fcntl.flock(lease, fcntl.LOCK_EX)
            return lease

        yield manager, activate


def _run(monkeypatch, steps, *, native=False):
    stop = threading.Event()
    ticks = iter(steps)
    children = []

    def launch(command, **kwargs):
        assert command == [
            sys.executable,
            "-IBm",
            "ear_device_exchange.worker",
            str(runtime.CONFIG),
        ]
        assert kwargs == dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL) | {
            "umask": 0o077
        }
        child = Mock()
        child.poll.return_value = None
        children.append(child)
        return child

    def tick(_timeout):
        step = next(ticks, None)
        if step is None:
            stop.set()
        else:
            step(children)

    monkeypatch.setattr(stop, "wait", tick)
    monkeypatch.setattr(runtime.subprocess, "Popen", launch)
    runtime.supervise(stop, native=native)
    assert next(ticks, None) is None
    return children


def test_compose_activation_restart_disable_and_revoke(control, monkeypatch):
    manager, activate = control
    manager.apply({"action": "enable", "revision": 0})
    probe = AsyncMock(side_effect=[SocketExchangeError("unavailable"), None, None, None])
    monkeypatch.setattr(runtime.SocketExchange, "require_ready", probe)

    def idle(children):
        assert not children
        activate()

    def pending(children):
        assert len(children) == 1 and manager.apply(None)["observed"] is None

    def rotate(children):
        assert manager.apply(None)["observed"] == {"revision": 1, "enabled": True}
        assert len(children) == 1
        activate()  # same intent, different lease and bearer

    def restart(children):
        assert len(children) == 2
        children[0].terminate.assert_called_once()
        manager.apply({"action": "restart", "revision": 1})

    def disable(children):
        assert len(children) == 3
        children[1].terminate.assert_called_once()
        assert manager.apply(None)["observed"] == {"revision": 2, "enabled": True}
        manager.apply({"action": "disable", "revision": 2})

    def disabled(children):
        children[2].terminate.assert_called_once()
        assert manager.apply(None)["observed"] == {"revision": 3, "enabled": False}

    children = _run(monkeypatch, [idle, pending, rotate, restart, disable, disabled])
    assert len(children) == 3 and probe.await_count == 4


@pytest.mark.parametrize("change", ["lease", "intent"])
def test_stale_readiness_never_acknowledged(control, monkeypatch, change):
    manager, activate = control
    manager.apply({"action": "enable", "revision": 0})
    lease = activate()

    async def stale():
        if change == "lease":
            lease.close()
        else:
            manager.apply({"action": "disable", "revision": 1})
        return True

    monkeypatch.setattr(runtime, "_ready", stale)
    children = _run(monkeypatch, [])
    children[0].terminate.assert_called_once()
    assert manager.apply(None)["observed"] is None


@pytest.mark.parametrize("native", [True, False])
def test_revocation_drains_and_native_exits(control, monkeypatch, native):
    manager, activate = control
    lease = activate()
    manager.apply({"action": "enable", "revision": 0})
    monkeypatch.setattr(runtime, "_ready", AsyncMock(return_value=True))

    def revoke(children):
        assert len(children) == 1
        lease.close()

    def idle(children):
        children[0].terminate.assert_called_once()

    children = _run(monkeypatch, [revoke] if native else [revoke, idle], native=native)
    children[0].wait.assert_called_once_with(timeout=12)
    assert len(children) == 1


def test_invalid_intent_stops_network_access(control, monkeypatch):
    manager, activate = control
    activate()
    manager.apply({"action": "enable", "revision": 0})
    monkeypatch.setattr(runtime, "_ready", AsyncMock(return_value=False))

    def invalidate(children):
        assert len(children) == 1
        manager.intent.path.write_bytes(b'{"enabled": true, "revision": false}')

    def idle(children):
        children[0].terminate.assert_called_once()
        assert not manager.receipt.path.exists()

    assert len(_run(monkeypatch, [invalidate, idle])) == 1


def test_crash_backoff_then_shutdown_drains_replacement(control, monkeypatch):
    manager, activate = control
    activate()
    manager.apply({"action": "enable", "revision": 0})
    # Replace only the runtime's clock, not asyncio's or the file lock deadline.
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(runtime, "time", clock)
    monkeypatch.setattr(runtime, "_ready", AsyncMock(return_value=True))

    def crash(children):
        children[0].poll.return_value = 1

    def backoff(children):
        assert len(children) == 1
        clock.monotonic.return_value = 103

    def recovered(children):
        assert len(children) == 2
        children[1].wait.side_effect = [subprocess.TimeoutExpired("module", 12), 0]

    children = _run(monkeypatch, [crash, backoff, recovered])
    children[0].terminate.assert_not_called()
    children[1].terminate.assert_called_once()
    children[1].kill.assert_called_once()
    assert children[1].wait.call_count == 2


def test_runtime_rejects_arbitrary_data_paths():
    result = subprocess.run(
        [sys.executable, "-IBm", "ear_device_exchange.runtime", "/tmp"],
        capture_output=True,
        timeout=15,
    )
    assert result.returncode != 0 and b"invalid device manager arguments" in result.stderr
