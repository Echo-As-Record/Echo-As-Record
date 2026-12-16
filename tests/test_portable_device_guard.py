"""The restricted supervisor probes immediately, before the worker has bound its socket."""

import json
import os
import runpy
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_device_probe_waits_for_bind_but_rejects_wrong_peer(tmp_path, monkeypatch):
    profile = SimpleNamespace(user=os.getuid(), device_group=os.getgid())
    monkeypatch.setitem(sys.modules, "ear_instance", SimpleNamespace(installed=lambda: profile))
    source = Path(__file__).resolve().parents[1] / "deploy/portable/native/device_guard.py"
    probe = runpy.run_path(str(source))["probe"]
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    config = control / "worker.json"
    config.write_text(json.dumps({"bearer": "synthetic"}))
    config.chmod(0o600)
    monkeypatch.chdir(tmp_path)
    Path("rpc").mkdir(mode=0o700)
    monkeypatch.setitem(probe.__globals__, "CONFIG", config)
    monkeypatch.setitem(probe.__globals__, "ROOT", Path("."))
    assert probe(os.getpid()) is False
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("rpc/device.sock")
        assert probe(os.getpid()) is False
        listener.listen(1)
        with pytest.raises(PermissionError, match="device protection"):
            probe(os.getpid() + 1)
        with listener.accept()[0] as peer:
            assert peer.recv(1) == b""  # Never send the bearer to the wrong PID.
