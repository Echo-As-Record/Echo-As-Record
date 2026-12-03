"""Synthetic bound adapters only: no service, device, or production access."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

# account-runtime is a script directory, not a Python package.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from fair_slot import (
        Binding,
        FairSlot,
        Readiness,
        ReadinessUnknown,
        SlotBusy,
        SlotHeld,
        SlotStateError,
        Snapshot,
    )
finally:
    sys.path.pop(0)


def bound(lane, *, readiness=Readiness.READY):
    return Binding(lane, lambda: Snapshot(readiness, lane.encode()), lambda snap: snap.config)


def dispatch(slot):
    with slot.acquire() as lease:
        return None if lease is None else (lease.claim.lane, lease.run())


def test_round_robin_survives_restart_and_registration_order(tmp_path):
    first = FairSlot(tmp_path, [bound("B"), bound("A")])
    first.initialize()
    assert dispatch(first) == ("A", b"A")
    lock = tmp_path / "slot.lock"
    inode = lock.stat().st_ino
    restarted = FairSlot(tmp_path, [bound("A"), bound("B")])
    assert dispatch(restarted) == ("B", b"B")
    assert dispatch(restarted) == ("A", b"A")
    assert lock.stat().st_ino == inode


def test_skip_disabled_unready_unknown_and_no_ready(tmp_path):
    slot = FairSlot(tmp_path, [bound("A"), bound("B")])
    slot.initialize()
    assert dispatch(slot) == ("A", b"A")
    idle = FairSlot(tmp_path, [bound("A", readiness=Readiness.UNREADY)])
    assert dispatch(idle) is None
    assert dispatch(slot) == ("B", b"B")  # idle scan did not move the cursor
    slot = FairSlot(
        tmp_path,
        [
            bound("A", readiness=Readiness.DISABLED),
            bound("B", readiness=Readiness.UNREADY),
            bound("C", readiness=Readiness.UNKNOWN),
            bound("D"),
        ],
    )
    assert dispatch(slot) == ("D", b"D")
    assert dispatch(slot) == ("D", b"D")


def test_strict_probe_failure_vetoes_even_an_earlier_ready_lane(tmp_path):
    def failed_probe():
        raise OSError("probe failed")

    def unexpected_run(_snapshot: Snapshot):
        pytest.fail("run called after the probe failed")

    slot = FairSlot(tmp_path, [bound("A"), Binding("B", failed_probe, unexpected_run)])
    slot.initialize()
    before = (tmp_path / "slot.json").read_bytes()
    with pytest.raises(ReadinessUnknown) as error, slot.acquire(freeze_on_unknown=True):
        pytest.fail("strict acquire yielded despite unknown readiness")
    assert error.value.lane == "B"
    assert (tmp_path / "slot.json").read_bytes() == before
    assert dispatch(slot) == ("A", b"A")
    restored = FairSlot(tmp_path, [bound("A"), bound("B")])
    with restored.acquire(freeze_on_unknown=True) as lease:
        assert lease is not None
        assert lease.run() == b"B"


def test_lease_uses_captured_configuration_once_and_only_inside_context(tmp_path):
    config = {"value": b"first"}
    calls = []

    def probe():
        return Snapshot(Readiness.READY, config["value"])

    slot = FairSlot(tmp_path, [Binding("A", probe, calls.append)])
    slot.initialize()
    with slot.acquire() as lease:
        assert lease is not None
        config["value"] = b"second"
        lease.run()
        with pytest.raises(RuntimeError, match="already run"):
            lease.run()
    with pytest.raises(RuntimeError, match="acquiring context"):
        lease.run()
    assert calls == [Snapshot(Readiness.READY, b"first")]
    assert b"first" not in (tmp_path / "slot.json").read_bytes()


def test_explicit_hold_blocks_all_lanes_until_matching_operator_resolution(tmp_path):
    first = FairSlot(tmp_path, [bound("B"), bound("A")])
    first.initialize()
    with first.acquire() as lease:
        assert lease is not None
        assert lease.run() == b"A"
        lease.hold()  # adapter cannot establish whether its effect landed
        with pytest.raises(SlotBusy):
            first.resolve(lease.claim.token)
    restarted = FairSlot(tmp_path, [bound("A"), bound("B")])
    assert restarted.pending() == lease.claim
    with pytest.raises(SlotHeld) as error:
        dispatch(restarted)
    assert error.value.claim == lease.claim
    with pytest.raises(SlotStateError):
        restarted.resolve("stale-token")
    assert restarted.pending() == lease.claim
    # Once the operator has verified the old worker is stopped and reconciled its effects:
    restarted.resolve(lease.claim.token)
    assert restarted.pending() is None
    assert dispatch(restarted) == ("B", b"B")


def test_callback_failure_keeps_hold_even_if_caught_inside_acquire(tmp_path):
    def fail_after_possible_effect(_snapshot):
        raise RuntimeError("effect unclear")

    slot = FairSlot(tmp_path, [Binding("A", bound("A").snapshot, fail_after_possible_effect)])
    slot.initialize()
    with slot.acquire() as lease, pytest.raises(RuntimeError, match="effect unclear"):
        assert lease is not None
        lease.run()
    with pytest.raises(SlotHeld):
        dispatch(slot)
    assert lease is not None
    assert slot.pending() == lease.claim


def test_missing_or_invalid_state_never_dispatches(tmp_path):
    slot = FairSlot(tmp_path, [bound("A")])
    with pytest.raises(SlotStateError, match="missing"):
        dispatch(slot)
    slot.initialize()
    with pytest.raises(SlotStateError, match="already exists"):
        slot.initialize()
    (tmp_path / "slot.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(SlotStateError, match="invalid"):
        dispatch(slot)


def test_failed_atomic_claim_does_not_dispatch_or_advance_cursor(tmp_path, monkeypatch):
    slot = FairSlot(tmp_path, [bound("A"), bound("B")])
    slot.initialize()
    assert dispatch(slot) == ("A", b"A")
    state_path = tmp_path / "slot.json"
    previous = state_path.read_bytes()

    def fail_replace(source, destination):
        assert source.parent == destination.parent == tmp_path
        raise OSError("simulated replace failure")

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="replace failure"), slot.acquire():
            pytest.fail("lease granted without a persisted claim")
    assert state_path.read_bytes() == previous
    assert not list(tmp_path.glob(".slot-*"))
    assert dispatch(slot) == ("B", b"B")


def test_duplicate_registration_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="unique"):
        FairSlot(tmp_path, [bound("A"), bound("A")])


CHILD = """
import os
import signal
import sys
from pathlib import Path
from fair_slot import Binding, FairSlot, Readiness, SlotBusy, Snapshot

slot = FairSlot(Path(sys.argv[1]), [
    Binding(lane, lambda: Snapshot(Readiness.READY), lambda _: os.kill(os.getpid(), signal.SIGKILL))
    for lane in ('A', 'B')
])
try:
    with slot.acquire() as lease:
        assert lease is not None
        lease.run()
except SlotBusy:
    sys.exit(42)
"""


def test_same_process_and_subprocess_exclusion_then_crash_recovery(tmp_path):
    slot = FairSlot(tmp_path, [bound("A"), bound("B")])
    slot.initialize()
    command = [sys.executable, "-B", "-c", CHILD, str(tmp_path)]
    directory = Path(__file__).resolve().parent
    with slot.acquire() as lease:
        assert lease is not None
        assert lease.run() == b"A"
        with pytest.raises(SlotBusy):
            dispatch(FairSlot(tmp_path, [bound("A"), bound("B")]))
        child = subprocess.run(command, cwd=directory, check=False, timeout=10)
        assert child.returncode == 42
    # A new child resumes at B and dies before recording completion.
    child = subprocess.run(command, cwd=directory, check=False, timeout=10)
    assert child.returncode == -9
    claim = slot.pending()
    assert claim is not None
    assert claim.lane == "B"
    with pytest.raises(SlotHeld):
        dispatch(slot)
    slot.resolve(claim.token)
    assert dispatch(slot) == ("A", b"A")
