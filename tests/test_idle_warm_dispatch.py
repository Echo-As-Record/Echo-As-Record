"""Cooperative resident scheduling tests (no wall-time or service-performance claim)."""

import os
import sys
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from modules.core.api.tests.test_dynamic_accounts import STORE_C, STORE_D, C, D

SCRIPTS = Path(__file__).resolve().parents[1] / "deploy/account-runtime"
sys.path.insert(0, str(SCRIPTS))
try:
    import managed_runtime as runtime
    from test_mapped_runtime import FairSlot, Readiness, provision
    from test_mapped_runtime import env as env
    from test_mapped_runtime import split as split
    from test_mapped_runtime import wiring as wiring
finally:
    sys.path.pop(0)


@pytest.mark.parametrize("arrival", ["verify", "selection", "extraction", "create-only"])
def test_resident_prioritizes_new_pending_without_preempting_work(env, wiring, arrival):
    cfg, mapped, slot, _ = wiring
    events = []
    stop = Event()
    host = runtime.Runtime(cfg, slot, mapped=mapped)
    requested = False

    def enqueue():
        nonlocal requested
        requested = True
        issue = env.directory.create(env.admin, subject=D)
        assert env.directory.runtime_status(D) == ("active", "uninitialized")
        if arrival != "create-only":
            assert env.directory.request_initialization(issue.credential) == "pending"
        events.append("enroll")

    def services(lane, check):
        check()
        name = lane.plan.subject
        assert env.directory.runtime_status(name) == ("active", "pending")
        events.append("services:" + name)
        return provision.VerifiedLane({C: STORE_C, D: STORE_D}[name])

    def verify(lane, check):
        name = lane.plan.subject
        if name == C and not requested and arrival in {"verify", "create-only"}:
            enqueue()
            check()  # safe read-only checkpoint midway through an old lane's verification
        events.append("verified:" + name)

        def extraction(_stop, permit):
            assert permit()
            events.append("start:" + name)
            if name == C and not requested:
                enqueue()
            check()  # a verifier can retain its callback for a subsequent job
            assert permit()  # after admission, a new pending neighbor cannot interrupt
            events.append("end:" + name)
            return False

        def readiness():
            if name == C and not requested and arrival == "selection":
                enqueue()
                return Readiness.READY  # do NOT persist a claim or run the launcher
            return Readiness.DISABLED

        return runtime.MappedWork((sys.executable,), readiness, extraction)

    mapped.backend.side_effect = services
    mapped.backend.verify_ready.side_effect = verify
    reports = []

    def report(result):
        reports.append(result)
        if result.status == "initialization_pending":
            assert env.directory.runtime_status(D) == ("active", "pending")
            assert not env.target(D).exists()
            assert FairSlot(slot, ()).pending() is None
            with pytest.raises(runtime.OwnerBusy):
                runtime.Runtime(cfg, slot, mapped=mapped).run(
                    serve=False, stop=Event(), report=Mock()
                )
        else:
            stop.set()

    host.run(serve=True, stop=stop, report=report)
    if arrival == "create-only":
        assert [r.status for r in reports] == ["done", "stopped"]
        assert env.directory.runtime_status(D) == ("active", "uninitialized")
        assert not env.target(D).exists() and not (env.resources / D).exists()
        return
    assert [r.status for r in reports] == ["initialization_pending", "done", "stopped"]
    assert env.directory.runtime_status(D) == ("active", "ready")
    assert events.count("services:" + D) == 1
    if arrival == "verify":
        assert events.index("services:" + D) < events.index("verified:" + C)
        assert all(r.recording_lane is None for r in reports)
    elif arrival == "selection":
        assert (
            reports[0].recording == "initialization_pending" and reports[0].recording_lane is None
        )
        assert events.index("enroll") < events.index("services:" + D) < events.index("start:" + C)
    else:
        assert events.index("start:" + C) < events.index("enroll") < events.index("end:" + C)
        assert events.index("end:" + C) < events.index("services:" + D)


def _changed_child(path):
    # The scheduler deliberately accepts a coarse hint. Drive distinct directory
    # stamps in tests that specifically exercise the *changed* branch, even on
    # filesystems where two creates in one clock tick have identical timestamps.
    before = path.parent.stat()
    path.touch()
    os.utime(path.parent, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))


def test_stamp_is_only_a_hint_and_does_not_lose_concurrent_change(tmp_path):
    calls = 0

    def pending():
        nonlocal calls
        calls += 1
        if calls == 1:
            # The API's final replacement can arrive while we are querying an older view.
            _changed_child(tmp_path / "queued")
            return False
        return True

    wake = runtime._InitializationWake(tmp_path, pending)
    assert not wake.due() and calls == 0
    _changed_child(tmp_path / "unrelated")
    assert not wake.due()
    assert wake.due() and calls == 2
    assert wake.due() and calls == 2


def test_missing_hint_and_retry_backoff_do_not_authorize_or_starve(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])
    directory = Mock()
    directory.pending_initializations.return_value = (C, D)
    selected = runtime._Pending(directory, {D: ("retry", 10.0)}, frozenset({C}))
    wake = runtime._InitializationWake(
        tmp_path / "unavailable", lambda: bool(selected.pending_initializations())
    )
    clock[0] = 5.0
    assert not wake.due()
    clock[0] = 10.0
    assert wake.due()


@pytest.mark.parametrize("mode", ["normal", "during-pass", "during-wait", "stop", "missing"])
def test_resident_wait_checks_metadata_only_and_preserves_poll(mode, tmp_path, monkeypatch):
    clock = [0.0]
    waits = []
    monkeypatch.setattr(runtime, "monotonic", lambda: clock[0])
    before = None if mode == "missing" else runtime._directory_stamp(tmp_path)
    if mode == "during-pass":
        _changed_child(tmp_path / "update")

    class Stop(Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout is not None
            waits.append(timeout)
            clock[0] += timeout
            if mode == "during-wait":
                _changed_child(tmp_path / "update")
            if mode == "stop":
                self.set()
            return self.is_set()

    assert runtime._wait_for_account_change(Stop(), tmp_path, before) == (mode == "stop")
    if mode == "normal":
        assert len(waits) >= 20 and max(waits) <= 0.05
        assert sum(waits) == pytest.approx(runtime._POLL)
    else:
        assert (
            waits
            == {
                "during-pass": [],
                "during-wait": [0.05],
                "stop": [0.05],
                "missing": [runtime._POLL],
            }[mode]
        )
