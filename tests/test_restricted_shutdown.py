"""Exit status contract for the restricted parent's directly owned children."""

import runpy
import select
import signal
import subprocess
import sys
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from deploy.portable.native.ear_instance import Instance

LAUNCHER = Path(__file__).resolve().parents[1] / "deploy/portable/native/restricted.py"
PRIVATE = "synthetic-private-argument"


@pytest.fixture
def launch(monkeypatch):
    profile = SimpleNamespace(installed=lambda: Instance.parse("default"))
    monkeypatch.setitem(sys.modules, "ear_instance", profile)
    return runpy.run_path(str(LAUNCHER))["launch"]


# The signal handler is installed before the handshake. No sleeps, real user data,
# privileged launcher setup or real services. TERM completes the synthetic job.
WORKER = """
import signal, sys

def finish(*_):
    raise SystemExit(int(sys.argv[1]))

mode = sys.argv[1]
handler = {'ignore': signal.SIG_IGN, 'default': signal.SIG_DFL}.get(mode, finish)
signal.signal(signal.SIGTERM, handler)
print('ready', flush=True)
while True:
    signal.pause()
"""


@contextmanager
def worker(mode):
    with subprocess.Popen(
        [sys.executable, "-IBS", "-c", WORKER, mode, PRIVATE], stdout=subprocess.PIPE
    ) as child:
        try:
            assert child.stdout is not None and select.select([child.stdout], [], [], 5)[0]
            assert child.stdout.readline() == b"ready\n"
            yield child
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


@pytest.mark.parametrize(
    ("mode", "expected", "reason"),
    [
        ("0", 0, "clean"),
        ("7", 7, "nonzero"),
        ("default", -signal.SIGTERM, "signal"),
        ("ignore", -signal.SIGKILL, "timeout"),
    ],
)
def test_application_exit_and_reverse_service_drain(
    launch, monkeypatch, capsys, mode, expected, reason
):
    # Real processes, but inject only the Popen handles: never run drop() in a checkout.
    with worker("0") as lanes, worker("0") as media, worker("0") as device, worker(mode) as app:
        children = [lanes, media, device, app]
        monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=children))
        outcome = (
            nullcontext()
            if expected == 0
            else pytest.raises(RuntimeError, match=f"app did not drain: {reason}")
        )
        with outcome, ExitStack() as stack:
            launch(stack, "lanes", [PRIVATE], 20)
            launch(stack, "media", [PRIVATE], 15)
            launch(stack, "device", [PRIVATE], 20)
            launch(stack, "app", [PRIVATE], 0 if mode == "ignore" else 120)
        assert [child.returncode for child in children] == [0, 0, 0, expected]
    log = capsys.readouterr().err
    assert PRIVATE not in log
    lines = log.splitlines()
    assert len(lines) == 4
    for role, line in zip(("app", "device", "media", "lanes"), lines, strict=True):
        assert line.startswith(f"restricted shutdown role={role} ")
        assert line.split("elapsed_ms=")[-1].isdigit()
    assert f"reason={reason} code={expected} " in lines[0]
    assert all("reason=clean code=0 " in line for line in lines[1:])


@pytest.mark.parametrize("role", ["app", "device", "media", "lanes"])
def test_nonzero_before_callback_is_not_success(launch, monkeypatch, role):
    child = Mock()
    child.poll.return_value = 1
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    with pytest.raises(RuntimeError), ExitStack() as stack:
        launch(stack, role, [PRIVATE], 20)
    assert child.method_calls == [call.poll()]


@pytest.mark.parametrize("role", ["device", "media", "lanes"])
def test_private_service_must_stay_alive_until_released(launch, monkeypatch, role):
    child = Mock()
    child.poll.return_value = 0
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    with (
        pytest.raises(RuntimeError, match=f"{role} did not drain: early-exit"),
        ExitStack() as stack,
    ):
        launch(stack, role, [PRIVATE], 20)
    assert child.method_calls == [call.poll()]


def test_application_can_finish_before_parent_stop(launch, monkeypatch):
    child = Mock()
    child.poll.return_value = 0
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    with ExitStack() as stack:
        launch(stack, "app", [PRIVATE], 120)
    assert child.method_calls == [call.poll()]


def test_timeout_cannot_be_reclassified_by_late_zero_exit(launch, monkeypatch, capsys):
    child = Mock()
    child.poll.return_value = None
    child.wait.side_effect = [subprocess.TimeoutExpired(PRIVATE, 15), 0]
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    with pytest.raises(RuntimeError, match="media did not drain: timeout"), ExitStack() as stack:
        launch(stack, "media", [PRIVATE], 15)
    child.kill.assert_called_once_with()
    assert "stage=force reason=timeout code=0 " in capsys.readouterr().err


def test_multiple_failures_keep_first_and_redact_wait_error(launch, monkeypatch, capsys):
    lanes, media, app = Mock(), Mock(), Mock()
    for child in (lanes, media, app):
        child.poll.return_value = None
    app.wait.return_value = 7
    media.wait.side_effect = OSError(PRIVATE)
    lanes.wait.return_value = -signal.SIGTERM
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=[lanes, media, app]))
    with (
        pytest.raises(RuntimeError, match="app did not drain: nonzero") as error,
        ExitStack() as stack,
    ):
        launch(stack, "lanes", [PRIVATE], 20)
        launch(stack, "media", [PRIVATE], 15)
        launch(stack, "app", [PRIVATE], 120)
    assert error.value.__notes__ == [
        "media did not drain: unconfirmed",
        "lanes did not drain: signal",
    ]
    log = capsys.readouterr().err
    assert PRIVATE not in log
    assert "role=media stage=drain reason=unconfirmed code=unknown " in log
    lanes.wait.assert_called_once_with(timeout=20)
    media.wait.assert_called_once_with(timeout=15)
    app.wait.assert_called_once_with(timeout=120)


def test_failed_diagnostic_preserves_supervision_and_cleanup(launch, monkeypatch):
    child = Mock()
    child.poll.return_value = None
    child.wait.return_value = 1
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    monkeypatch.setattr(sys, "stderr", SimpleNamespace(write=Mock(side_effect=OSError(PRIVATE))))
    with pytest.raises(ValueError, match="supervision") as error, ExitStack() as stack:
        launch(stack, "device", [PRIVATE], 20)
        raise ValueError("supervision")
    assert error.value.__notes__ == ["device did not drain: nonzero"]
    child.wait.assert_called_once_with(timeout=20)
