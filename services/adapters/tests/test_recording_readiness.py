"""The watch loop advertises only after both configured local preflights."""

from __future__ import annotations

import socket
import sys
from contextlib import ExitStack

import httpx
import pytest
from ear_adapter.recording_intake import IntakeStorageError, RecordingIntake, RecordingWorker

from tools import ear_recording_preprocess as cli

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux recording worker")


@pytest.mark.parametrize("scenario", ["watch", "once", "no_sockets", "no_listener", "bad_identity"])
def test_processing_requires_verified_watch_loop(tmp_path, monkeypatch, scenario):
    intake = RecordingIntake(tmp_path / "spool")
    intake.arm_new_uploads()
    stop = cli._Shutdown()
    calls = []
    # Socket paths must stay below the Linux pathname limit.
    with ExitStack() as stack:
        for name in ("d", "r"):
            parent = tmp_path / name
            parent.mkdir(mode=0o700)
            path = parent / "s"
            listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            listener.bind(str(path))
            path.chmod(0o600)
            if name == "d" or scenario != "no_listener":
                listener.listen()

        def identity(request: httpx.Request):
            assert request.url.path == "/v1/recording-publish/identity"
            assert not intake.processing_ready()
            calls.append("identity")
            return httpx.Response(
                403 if scenario == "bad_identity" else 200,
                json={"codec": 1, "scope": "recording_publish"},
            )

        def run_one(*_):
            assert intake.processing_ready() == (scenario == "watch")
            calls.append("claim")
            stop.request()  # SIGTERM/SIGINT callbacks withdraw before the claim returns.
            assert not intake.processing_ready()
            return False

        monkeypatch.setattr(cli, "_transport", lambda: httpx.MockTransport(identity))
        monkeypatch.setattr(RecordingWorker, "run_one", run_one)
        settings = cli.Settings(
            intake.root,
            tmp_path,
            "ear-native/0.1.0+test",
            (sys.executable,),
            sys.executable,
            sys.executable,
            "http://127.0.0.1:1",
            "s" * 43,
            offline_sockets=None
            if scenario == "no_sockets"
            else (tmp_path / "d/s", tmp_path / "r/s"),
        )
        if scenario in ("bad_identity", "no_listener"):
            with pytest.raises(IntakeStorageError):
                cli._run(settings, stop, watch=True)
            assert calls == ["identity"]
        else:
            assert cli._run(settings, stop, watch=scenario != "once") == (
                "idle" if scenario == "once" else "stopped"
            )
            assert calls == ["identity", "claim"]
    assert not intake.processing_ready()
