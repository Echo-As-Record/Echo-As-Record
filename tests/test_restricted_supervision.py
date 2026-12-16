"""A failed account restore must stop the service and preserve a safe diagnostic."""

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from deploy.portable.native.supervisor import diagnostic

ROOT = Path(__file__).resolve().parents[1]


def test_supervision_failure_location_survives_cleanup_without_error_text(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    monkeypatch.syspath_prepend(str(ROOT / "deploy/account-runtime"))
    from deploy.portable import control

    finished = threading.Event()

    def fail_restore(*args):
        raise ValueError("synthetic secret from account")

    def fail_close():
        finished.set()
        raise OSError("synthetic secret from cleanup")

    monkeypatch.setattr(control.modules, "running", fail_restore)
    server = SimpleNamespace(should_exit=False)
    with (
        pytest.raises(RuntimeError, match=r"^account supervision stopped$") as failure,
        control._watch(Mock(close=fail_close), Mock(), server, data=tmp_path, plan=None),
    ):
        assert finished.wait(timeout=5)
    assert server.should_exit
    assert diagnostic(failure.value) == (
        f"RuntimeError at {Path(__file__).name}:{fail_restore.__code__.co_firstlineno + 1}"
    )
    assert failure.value.__cause__ is None
