"""Native stop intent before Web owns a listener, through the last resource release."""

import signal
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_api.portable_bootstrap import initialize

from deploy.portable.native import lifecycle as lc
from deploy.portable.native.web_listener import WebLoop


@pytest.fixture
def signals():
    # Never deliver a default TERM/HUP to pytest, even if registration regresses.
    def unexpected(*_):
        pytest.fail("signal escaped the instance lifetime")

    with ExitStack() as stack:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            prior = signal.signal(sig, unexpected)
            stack.callback(signal.signal, sig, prior)
        yield signal.raise_signal
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            assert signal.getsignal(sig) is unexpected


@pytest.fixture
def activation(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/account-runtime"))
    from deploy.portable import control

    intake, data, config, handoff = (
        tmp_path / name for name in ("device/state/data", "data", "config", "handoff")
    )
    for path in (intake, data, config, handoff):
        path.mkdir(mode=0o700, parents=True)
    cfg = config / "api.json"
    initialize(intake, cfg, handoff / "owner.json", 18187)
    backend = Mock()
    monkeypatch.setattr(control, "ping", Mock())
    monkeypatch.setattr(control, "Backend", Mock(return_value=backend))
    monkeypatch.setattr(control.modules, "configure", Mock(return_value=({}, ())))
    create_app = Mock()
    monkeypatch.setattr(control, "create_multiuser_app", create_app)

    def activate(cluster, owner):
        return control.activate(
            tmp_path,
            data,
            cfg,
            cluster,
            compose=False,
            restricted=tmp_path,
            check_starting=owner.check_starting,
        )

    def first_cluster(bundle, root, instance):
        (root / "run").mkdir(mode=0o700)
        (root / "cluster.json").touch(mode=0o600)
        return nullcontext("not-connected")

    # Complete the initial binding with no active accounts, then simulate a restart.
    with activate(first_cluster, lc.Control(18187, None, None)):
        pass
    create_app.reset_mock()
    backend.reset_mock()
    return control, backend, activate


@pytest.mark.parametrize("phase", ["database", "first", "last"])
@pytest.mark.parametrize("failure", [None, "cleanup"])
def test_cancel_at_safe_boundary_unwinds_in_order(activation, signals, monkeypatch, phase, failure):
    control, backend, activate = activation
    owner = lc.Control(18187, None, None)
    seen = []
    rows = [(name, "active", "ready") for name in ("first", "last")]
    monkeypatch.setattr(control.AccountDirectory, "runtime_snapshot", lambda _: rows)

    @contextmanager
    def cluster(*_):
        try:
            if phase == "database":
                signals(signal.SIGINT)
            yield "not-connected"
        finally:
            signals(signal.SIGTERM)  # Repeated stop must not interrupt the last owner.
            seen.append("database-close")
            if failure:
                raise OSError("cleanup failed")

    def restore(_, name):
        if name == phase:
            signals(signal.SIGTERM)
        seen.append(name)  # The current restore must return normally.

    monkeypatch.setattr(control, "_restore", restore)
    backend.close.side_effect = lambda: seen.append("accounts-close")
    outcome = pytest.raises(OSError, match="cleanup failed") if failure else nullcontext()
    with outcome, owner.signals(), activate(cluster, owner):
        pytest.fail("cancelled activation reached Web")
    expected = {"database": [], "first": ["first"], "last": ["first", "last"]}[phase]
    assert seen == expected + ([] if phase == "database" else ["accounts-close"]) + [
        "database-close"
    ]
    assert owner.stopping and not owner.ready
    control.create_multiuser_app.assert_not_called()


def test_stop_does_not_hide_failed_restore(activation, signals, monkeypatch):
    control, backend, activate = activation
    owner = lc.Control(18187, None, None)
    monkeypatch.setattr(
        control.AccountDirectory, "runtime_snapshot", lambda _: [("a", "active", "ready")]
    )

    def restore(*_):
        signals(signal.SIGTERM)
        raise ValueError("restore failed")

    monkeypatch.setattr(control, "_restore", restore)
    with (
        pytest.raises(ValueError, match="restore failed"),
        owner.signals(),
        activate(lambda *_: nullcontext("not-connected"), owner),
    ):
        pytest.fail("failed activation reached Web")
    backend.close.assert_called_once_with()


def test_stop_before_publication_is_visible_to_monitor(signals):
    owner = lc.Control(18187, None, None)
    with owner.signals():
        loop = WebLoop(owner, None, None)
        signals(signal.SIGTERM)
        assert loop.should_exit
        owner.runtime = loop, Mock()
        signals(signal.SIGHUP)
        assert not loop.reload_requested
        assert owner.snapshot()["status"] == "stopping"


def test_reload_is_not_stop_and_stop_wins_over_pending_reload(signals, monkeypatch):
    owner = lc.Control(18187, None, None)
    with owner.signals():
        loop = WebLoop(owner, None, None)
        server = SimpleNamespace(should_exit=False, started=True)
        monkeypatch.setattr(loop, "server", server)
        owner.runtime = loop, Mock()
        signals(signal.SIGHUP)
        assert loop.reload_requested and not owner.stopping
        signals(signal.SIGINT)
        assert loop.should_exit and server.should_exit and not loop.started
        web = Mock()
        loop.run(None, None, web, None)
        web.close.assert_called_once_with()


def test_stopped_start_never_acknowledges_ready(signals, monkeypatch):
    notify, log = Mock(), Mock()
    owner = lc.Control(18187, log, notify)
    owner.runtime = SimpleNamespace(started=True, should_exit=False), lambda: ({}, True, True)
    monkeypatch.setattr(lc, "web_live", lambda _: True)
    log.write.side_effect = lambda *_: signals(signal.SIGTERM)
    with owner.signals():
        owner.serve(Mock())
    assert owner.stopping and not owner.ready
    notify.sendall.assert_not_called()
