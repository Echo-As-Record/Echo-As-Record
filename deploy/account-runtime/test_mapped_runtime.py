"""Mapped Runtime wiring only; no mapped services, models or deployment."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import managed_runtime as runtime
    from fair_slot import FairSlot, Readiness
    from managed_directory_client import ManagedDirectoryClient
    from managed_directory_worker import _handle, _request, frame
    from test_provision_layout_backend import STORE_C, C, _stock_exchange, provision
    from test_provision_layout_backend import env as env
    from test_provision_layout_backend import split as split
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux mapped runtime")


@pytest.fixture
def wiring(env, split, monkeypatch):
    cfg, layout, _, _ = split
    inv = layout.inventory
    host = inv.managed_runtime_resources_directory.parent
    slot = host / "slot"
    slot.mkdir(0o700)
    FairSlot(slot, ()).initialize()
    events = []
    directory = ManagedDirectoryClient(
        (
            sys.executable,
            "-I",
            "-B",
            str(HERE / "managed_directory_worker.py"),
            str(inv.account_directory_file),
        )
    )

    # Run the stock framed lifecycle worker and mapped layout handler in-process
    # here. Their private subprocess transports have separate coverage.
    def lifecycle(raw):
        request = _request(raw)
        events.append(request["op"])
        if request["op"] == "finish_initialization":
            assert request["ready"] is False
        return frame(_handle(inv.account_directory_file, request))

    stock_layout = _stock_exchange(env)
    monkeypatch.setattr(directory, "_exchange", lifecycle)

    def layout_exchange(client, op, frame):
        events.append(op)
        return stock_layout(client, op, frame)

    monkeypatch.setattr(type(layout), "_exchange", layout_exchange)
    backend = Mock()
    backend.check_launches.return_value = True

    def services(lane, check):
        check()
        assert lane.root == inv.managed_runtime_resources_directory / C
        assert env.directory.runtime_status(C) == ("active", "pending")
        assert (env.resources / C / "spool" / "intake.sqlite3").is_file()
        events.append("services")
        return provision.VerifiedLane(STORE_C)

    backend.side_effect = services
    fallback = Mock(side_effect=AssertionError("legacy path called"))
    for name in ("AccountDirectory", "LocalLaneBackend", "_work", "_slot", "_owner"):
        monkeypatch.setattr(runtime, name, fallback)
    monkeypatch.setattr(runtime.recording_slot, "dispatch", fallback)
    monkeypatch.setattr(runtime.mvp_worker, "run_extraction_tick", fallback)
    yield cfg, runtime.MappedRuntime(directory, layout, backend), slot, events
    fallback.assert_not_called()


@pytest.mark.parametrize("case", ["idle", "disable", "lost"])
def test_reconcile_and_dispatch_under_host_owner(env, wiring, tmp_path, case):
    cfg, mapped, slot, events = wiring
    arrived = tmp_path / "sanitized-recording-started"
    observed = tmp_path / "sanitized-continue"
    script = """
import pathlib, signal, sys
signal.alarm(5)
pathlib.Path(sys.argv[1]).touch()
print('{"status":"at_gate"}', flush=True)
permission = sys.stdin.buffer.read()
if permission == b'continue\\n':
    pathlib.Path(sys.argv[2]).touch()
    if sys.argv[3] == 'lost':
        raise SystemExit(1)
    print('{"status":"idle"}')
else:
    assert not permission
    print('{"status":"refused"}')
"""
    argv = (sys.executable, "-I", "-B", "-c", script, str(arrived), str(observed), case)
    other_slot = slot.with_name("other-slot")

    def probe():
        events.append("gate-probe" if arrived.exists() else "selection-probe")
        if arrived.exists():
            with pytest.raises(runtime.SlotBusy):
                FairSlot(slot, ()).pending()
            with pytest.raises(runtime.OwnerBusy):
                runtime.Runtime(cfg, other_slot, mapped=mapped).run(
                    serve=False, stop=Event(), report=lambda _: None
                )
            if case == "disable":
                env.directory.disable(env.admin, subject=C, expected_revision=1)
        return Readiness.READY

    def verify(lane, check):
        assert lane.plan.subject == C
        check()
        assert env.target(C).is_file()
        events.append("verify-ready")
        # Extraction is deliberately an admission-only test double; executes no work.
        return runtime.MappedWork(argv, probe, extraction)

    def extraction(stop, permit):
        assert not stop.is_set() and permit()
        assert arrived.exists() and observed.exists()
        events.append("extraction-fixture")
        return False

    mapped.backend.verify_ready.side_effect = verify
    reports = []
    host = runtime.Runtime(cfg, slot, mapped=mapped)
    result = host.run(serve=False, stop=Event(), report=reports.append)
    assert reports == [result]
    assert result.provisioning == {C: "ready"}
    assert result.prerequisites == {C: "verified"}
    assert result.recording == {"idle": "idle", "disable": "refused", "lost": "unknown"}[case]
    assert result.recording_lane == C
    assert result.extraction == {C: "not_admitted"}
    assert arrived.exists() and observed.exists() == (case != "disable")
    assert (FairSlot(slot, ()).pending() is not None) == (case == "lost")
    wanted = [
        "prepare",
        "services",
        "publish",
        "runtime_status",
        "snapshot",
        "verify",
        "verify-ready",
        "selection-probe",
        "gate-probe",
    ]
    cursor = 0
    for step in wanted:
        cursor = events.index(step, cursor) + 1
    assert ("extraction-fixture" in events) == (case != "disable")
    assert "finish_initialization" not in events  # Publication owns the ready CAS.
    assert "token" not in asdict(result)
    for name in (runtime._LOCK, runtime._BINDING):
        assert (slot.parent / name).is_file()
        assert not (mapped.layout.inventory.account_directory_file.parent / name).exists()
    assert not other_slot.exists()
    if case in {"idle", "lost"}:
        persisted = host.run(serve=False, stop=Event(), report=reports.append)
        if case == "lost":
            assert persisted.recording == "slot_held"
        assert events.count("services") == events.count("prepare") == events.count("publish") == 1


def test_verified_lane_reaches_external_module_fence_without_touching_other_subject(wiring):
    """Selector/wiring proof only: mapped backend verification is a fixture."""
    cfg, mapped, slot, _ = wiring
    mod = runtime.managed_module_tick
    ext = mod.Extensions.model_validate(
        {
            "bindings": [
                {
                    "subject": s,
                    "module_id": "maptrail_fixture",
                    "socket_path": f"/run/{s}/maptrail.sock",
                    "worker_uid": 15000 + i,
                    "permit_token": t * 43,
                }
                for i, (s, t) in enumerate(((C, "a"), ("absent", "b")))
            ]
        }
    )
    cfg = cfg.model_copy(update={"module_extensions": ext})
    mod.init_ledger(slot.parent)
    mod._reserve(slot.parent, C + ":maptrail_fixture", "b" * 32)
    mapped.backend.verify_ready.return_value = runtime.MappedWork(
        (sys.executable, "-I", "-c", "raise AssertionError('disabled recording ran')"),
        lambda: Readiness.DISABLED,
        lambda *_: False,
    )
    host = runtime.Runtime(cfg, slot, mapped=mapped)
    if os.geteuid() == 0:
        with pytest.raises(ValueError, match="dedicated UIDs"):
            host.run(serve=False, stop=Event(), report=lambda _: None)
        return
    result = host.run(serve=False, stop=Event(), report=lambda _: None)
    assert result.prerequisites[C] == "verified"
    assert result.modules == {C: {"maptrail_fixture": {"tick": "unknown"}}}


def test_resident_extension_rotation_ignores_denial_and_removed_accounts(wiring):
    cfg, mapped, slot, _ = wiring
    mod = runtime.managed_module_tick
    bindings = tuple(
        mod.Binding.model_validate(
            {
                "subject": s,
                "module_id": "gps_fixture",
                "socket_path": f"/run/{s}/tick",
                "worker_uid": 16000 + i,
                "permit_token": t * 43,
            }
        )
        for i, (s, t) in enumerate((("alpha", "a"), ("beta", "b"), ("cedar", "c")))
    )
    cfg = cfg.model_copy(update={"module_extensions": mod.Extensions(bindings=bindings)})
    host = runtime.Runtime(cfg, slot, mapped=mapped)
    work = {
        b.subject: runtime.MappedWork(
            (sys.executable,), lambda: Readiness.DISABLED, lambda *_: False
        )
        for b in bindings
    }
    mod.init_ledger(slot.parent)
    assert host._extension_bindings(work) == bindings  # standalone --once scans all
    host._rotate_modules = True
    (a,) = host._extension_bindings(work)
    assert (
        a.subject == "alpha"
        and mod.dispatch(slot.parent, a, "http://127.0.0.1:1", lambda: False) == "not_admitted"
    )
    (b,) = host._extension_bindings(work)
    assert (
        b.subject == "beta"
        and mod.dispatch(slot.parent, b, "http://127.0.0.1:1", lambda: True) == "unavailable"
    )
    assert host._extension_bindings(work) == (bindings[2],)
    work.pop("alpha")
    assert host._extension_bindings(work) == (bindings[1],)


def test_opt_in_without_verified_launches_is_closed(wiring):
    cfg, mapped, slot, events = wiring
    failed = subprocess.run(
        [
            sys.executable,
            str(HERE / "managed_runtime.py"),
            "--config",
            "/not/read",
            "--slot-directory",
            str(slot),
            "--serve",
            "--mapped",
        ],
        capture_output=True,
        timeout=8,
        check=False,
    )
    assert failed.returncode == 1 and not failed.stderr
    assert json.loads(failed.stdout)["status"] == "unavailable"
    mapped.backend.check_launches.return_value = False
    with pytest.raises(ValueError, match="launch paths not verified"):
        runtime.Runtime(cfg, slot, mapped=mapped).run(
            serve=True, stop=Event(), report=lambda _: pytest.fail("unexpected report")
        )
    assert not events
    assert not (slot.parent / runtime._BINDING).exists()
    assert FairSlot(slot, ()).pending() is None
    mapped.backend.assert_not_called()
    mapped.backend.verify_ready.assert_not_called()


def test_unknown_before_publication_can_block_only_via_directory_cas(wiring):
    cfg, mapped, slot, events = wiring
    mapped.backend.side_effect = provision.UnknownOutcome("synthetic verification fault")
    result = runtime.Runtime(cfg, slot, mapped=mapped).run(
        serve=False, stop=Event(), report=lambda _: None
    )
    assert result.provisioning == {C: "unknown"}
    assert events.count("finish_initialization") == 1
    assert mapped.directory.runtime_status(C) == ("active", "blocked")
    assert "publish" not in events
    assert result.recording == "no_enabled_lane"
    mapped.backend.verify_ready.assert_not_called()


def test_unattested_publication_never_issues_compensating_cas(wiring, monkeypatch):
    cfg, mapped, slot, events = wiring
    layout_type = type(mapped.layout)
    original = layout_type._exchange

    def wrong_ack(layout, op, frame):
        if op == "publish":
            return b'{"status":"ready"}\n'
        return original(layout, op, frame)

    monkeypatch.setattr(layout_type, "_exchange", wrong_ack)
    result = runtime.Runtime(cfg, slot, mapped=mapped).run(
        serve=False, stop=Event(), report=lambda _: None
    )
    assert result.provisioning == {C: "unknown"}
    assert mapped.directory.runtime_status(C) == ("active", "pending")
    assert "finish_initialization" not in events
    assert result.recording == "no_enabled_lane"
    mapped.backend.verify_ready.assert_not_called()


def test_no_launch_binding_means_no_dispatch(wiring):
    cfg, mapped, slot, _events = wiring
    mapped.backend.verify_ready.return_value = None
    result = runtime.Runtime(cfg, slot, mapped=mapped).run(
        serve=False, stop=Event(), report=lambda _: None
    )
    assert result.provisioning == {C: "ready"}
    assert result.prerequisites == {C: "unverified"}
    assert result.status == "degraded" and result.recording == "refresh_unavailable"
    assert not result.extraction and FairSlot(slot, ()).pending() is None
