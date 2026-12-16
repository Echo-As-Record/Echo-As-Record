"""Controlled stop races with real scheduler, monitor and private listener lifetimes."""

import runpy
import subprocess
import sys
import threading
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from ear_module_sdk.bindings import Bindings

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
PRIVATE = "synthetic-private"


@pytest.fixture
def control(monkeypatch):
    monkeypatch.syspath_prepend(str(DEPLOY / "account-runtime"))
    from deploy.portable import control

    return control


@pytest.fixture
def lanes(control, monkeypatch, tmp_path):
    from deploy.portable.bridge import listener

    # Only policy and external services are doubles. Use the real teardown stack,
    # two private sockets and the actual ModuleContext admission checks.
    backend = Mock(sockets=tmp_path, live={})
    backend.close.side_effect = lambda: control.Backend.close(backend)
    backend.ports.return_value = {}
    directory = Mock()
    directory.runtime_status.return_value = ("active", "ready")
    directory.runtime_snapshot.return_value = []
    directory.pending_initializations.return_value = ()
    directory.runtime_admission.side_effect = lambda _: nullcontext(True)
    directory.module_execution_lease.side_effect = lambda _: nullcontext()
    settings = SimpleNamespace(revision=1, values={})
    policy = Mock()
    policy.enabled.return_value = True
    policy.saved.return_value = policy.global_saved.return_value = settings
    controls = Mock()
    controls.admission.side_effect = lambda: nullcontext(policy)
    controls.bind_for_task.return_value.return_value = SimpleNamespace(
        global_settings=settings, account_settings=settings
    )
    controls.confirmed_requests.return_value = ()
    monkeypatch.setattr(control.modules, "AccountModuleControls", Mock(return_value=controls))
    server = SimpleNamespace(should_exit=False, server=SimpleNamespace(should_exit=False))
    adapter = SimpleNamespace(run=Mock())
    item = control.modules.Installation("example", adapter, {}, None, Bindings(version=1), {})
    host_created = threading.Event()
    hosts = []

    class Host(control.modules.ModuleHost):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            hosts.append(self)
            host_created.set()

    monkeypatch.setattr(control.modules, "ModuleHost", Host)
    paths = []
    with ExitStack() as cleanup:
        for subject in (PRIVATE, "second"):
            root = tmp_path / subject
            root.mkdir(mode=0o700)
            lane = SimpleNamespace(plan=SimpleNamespace(subject=subject), root=root)
            owned = cleanup.enter_context(ExitStack())
            paths.append(root / "test.sock")
            owned.enter_context(listener(paths[-1]))
            backend.live[subject] = (lane, owned, Mock(), None)
        watch = control._watch(backend, directory, server, data=tmp_path, plan=({}, (item,)))
        yield SimpleNamespace(
            backend=backend,
            directory=directory,
            server=server,
            policy=policy,
            run=adapter.run,
            paths=paths,
            watch=watch,
            hosts=hosts,
            created=host_created,
        )


def test_web_drain_fences_claim_without_stopping_on_reload(lanes):
    observed = []
    done = threading.Event()

    def run(context):
        # A Web-only reload replaces the inner listener, not the instance.
        lanes.server.server.should_exit = True
        observed.append((context.stopping(), context.authorized()))
        lanes.server.should_exit = True
        observed.append((context.stopping(), context.admit()))
        done.set()
        return "stopped"

    lanes.run.side_effect = run
    with lanes.watch:
        assert done.wait(5)
        assert observed == [(False, True), (True, False)]
        assert all(path.is_socket() for path in lanes.paths)
    assert lanes.run.call_count == 1
    assert not lanes.backend.live and not any(path.exists() for path in lanes.paths)


def test_stop_during_final_policy_read_refuses_new_claim(lanes):
    decisions = []
    done = threading.Event()

    def read(_):
        lanes.server.should_exit = True
        return lanes.policy.saved.return_value

    def run(context):
        lanes.policy.saved.side_effect = read
        decisions.append(context.admit())
        done.set()
        return "refused"

    lanes.run.side_effect = run
    with lanes.watch:
        assert done.wait(5)
    assert decisions == [False]


@pytest.mark.parametrize("query", ["runtime_snapshot", "pending_initializations"])
def test_stop_during_snapshot_skips_restore_and_pending(control, lanes, monkeypatch, query):
    entered, release = threading.Event(), threading.Event()
    restore, provision = Mock(), Mock()
    monkeypatch.setattr(control, "_restore", restore)
    monkeypatch.setattr(control.pa, "reconcile_once", provision)
    lanes.directory.pending_initializations.return_value = ("pending",)

    def snapshot():
        entered.set()
        assert release.wait(5)
        if query == "pending_initializations":
            return ("pending",)
        return [("other", "active", "ready")]

    getattr(lanes.directory, query).side_effect = snapshot
    with lanes.watch:
        try:
            assert entered.wait(5)
            lanes.server.should_exit = True
        finally:
            release.set()
    restore.assert_not_called()
    provision.assert_not_called()
    lanes.backend.close.assert_called_once()


@pytest.mark.parametrize("failure", [False, True])
def test_supervisor_signals_before_join_and_preserves_inflight(lanes, failure, capsys):
    claimed, release = threading.Event(), threading.Event()
    seen = []

    def run(context):
        if not context.admit():
            return "refused"
        claimed.set()
        if not release.wait(6):
            seen.append("timeout")
        seen.append((context.subject, all(path.is_socket() for path in lanes.paths)))
        if failure:
            raise RuntimeError(PRIVATE)
        return "commit_unknown"

    def broken(_):
        assert claimed.wait(5)
        raise RuntimeError(PRIVATE)

    lanes.run.side_effect = run
    lanes.directory.runtime_status.side_effect = broken
    before_release = []
    with pytest.raises(RuntimeError, match=r"^account supervision stopped$"), lanes.watch:
        try:
            if claimed.wait(5) and lanes.hosts[0].stop.wait(5):
                before_release.append((lanes.server.should_exit, lanes.backend.close.called))
        finally:
            release.set()
    # Assert after unwinding: the expected supervision failure can mask an inner assertion.
    assert before_release == [(True, False)]
    assert seen == [(PRIVATE, True)]
    assert lanes.hosts[0].status == {
        (PRIVATE, "example"): "unavailable" if failure else "commit_unknown"
    }
    assert lanes.run.call_count == 1
    assert not lanes.backend.live and not any(path.exists() for path in lanes.paths)
    assert PRIVATE not in capsys.readouterr().err


def test_shutdown_reports_blocked_owners_without_releasing_early(control, lanes, monkeypatch):
    # Each owner deliberately stays blocked until the caller has observed that stage.
    # Only the diagnostic interval is shortened; no simulated deadline abandons work.
    waiting = {
        name: threading.Event() for name in ("account-monitor", "module-drain", "account-close")
    }
    entered = threading.Event()
    claimed = threading.Event()
    observations = []
    messages = []

    def monitor(_):
        entered.set()
        if not waiting["account-monitor"].wait(5):
            raise RuntimeError(PRIVATE)
        return "active", "ready"

    def run(context):
        if not context.admit():
            return "refused"
        claimed.set()
        released = waiting["module-drain"].wait(5)
        observations.append((released, context.stopping(), not lanes.backend.close.called))
        return "commit_unknown"

    def close():
        if not waiting["account-close"].wait(5):
            raise RuntimeError(PRIVATE)
        control.Backend.close(lanes.backend)

    def write(line):
        if line.strip():
            messages.append(line)
            for name, gate in waiting.items():
                if f"stage={name} " in line:
                    gate.set()

    monkeypatch.setattr(control, "_DRAIN_REPORT_SECONDS", 0.01)
    monkeypatch.setattr(control, "sys", SimpleNamespace(stderr=SimpleNamespace(write=write)))
    lanes.directory.runtime_status.side_effect = monitor
    lanes.backend.close.side_effect = close
    lanes.run.side_effect = run
    with lanes.watch:
        assert entered.wait(5) and claimed.wait(5)
    assert observations == [(True, True, True)]
    assert len(messages) == len(waiting)
    for line, name in zip(messages, waiting, strict=True):
        prefix = f"shutdown waiting stage={name} elapsed_ms="
        assert line.startswith(prefix) and line.removeprefix(prefix).isdigit()
    assert lanes.run.call_count == 1
    assert not any(path.exists() for path in lanes.paths)


def test_failed_lane_cleanup_still_closes_other_owned_lanes(lanes):
    failure = Mock(side_effect=OSError(PRIVATE))
    lanes.backend.live["second"][1].callback(failure)
    with pytest.raises(RuntimeError, match=r"^account supervision stopped$"), lanes.watch:
        pass
    failure.assert_called_once()
    assert lanes.server.should_exit
    assert not any(path.exists() for path in lanes.paths)
    lanes.run.assert_not_called()


def test_cleanup_does_not_unlink_replaced_endpoint(lanes):
    path = lanes.paths[0]
    replacement = path.with_name("replacement")
    replacement.write_text(PRIVATE)
    assert path.is_socket() and path.parent == replacement.parent
    replacement.replace(path)
    with lanes.watch:
        assert lanes.created.wait(5)
    assert path.read_text() == PRIVATE
    assert not lanes.paths[1].exists()


def test_restricted_grace_expiry_is_not_clean_shutdown(monkeypatch):
    from deploy.portable.native.ear_instance import Instance

    monkeypatch.setitem(
        sys.modules, "ear_instance", SimpleNamespace(installed=lambda: Instance.parse("default"))
    )
    stop = runpy.run_path(str(DEPLOY / "portable/native/restricted.py"))["stop"]
    child = Mock()
    child.poll.return_value = None
    child.wait.side_effect = [subprocess.TimeoutExpired(PRIVATE, 120), -9]
    with pytest.raises(RuntimeError, match=r"^app did not drain: timeout$"):
        stop(child, 120, role="app")
    assert child.method_calls == [
        call.poll(),
        call.terminate(),
        call.wait(timeout=120),
        call.kill(),
        call.wait(),
    ]
