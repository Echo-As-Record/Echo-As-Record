"""Exercise the real owner socket and shutdown barrier without a database or daemon."""

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from deploy.portable.native import lifecycle as lc
from deploy.portable.native.events import EventLog


def test_stopped_starting_and_degraded_are_not_ready(monkeypatch, tmp_path):
    assert lc.status(lc.control_address(tmp_path)) == {"status": "stopped"}
    control = lc.Control(18186, None, None)
    assert control.snapshot()["status"] == "starting"
    server = SimpleNamespace(started=True, should_exit=False)
    monkeypatch.setattr(lc, "web_live", lambda port: True)
    for pg, watcher in ((False, True), (True, False), (True, True)):
        control.runtime = server, lambda db=pg, alive=watcher: ({"ready": 0}, db, alive)
        assert control.snapshot()["status"] == ("running" if pg and watcher else "degraded")
    monkeypatch.setattr(lc, "web_live", lambda port: False)
    assert control.snapshot()["status"] == "degraded"


@pytest.mark.parametrize("fail", [False, True])
def test_stop_requires_clean_exit_and_releases_singleton(monkeypatch, tmp_path, fail):
    address = lc.control_address(tmp_path)
    shutdown = threading.Event()
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(lc, "web_live", lambda port: True)

    class Server:
        def __init__(self):
            self.started = True

        @property
        def should_exit(self):
            return shutdown.is_set()

        @should_exit.setter
        def should_exit(self, value):
            if value:
                shutdown.set()

    def serve():
        control = lc.Control(18186, EventLog(tmp_path, 1, 1, "info"), None)
        with lc.channel() as operation, control.listen(address, operation):
            control.runtime = Server(), lambda: ({"ready": 1}, True, True)
            started.set()
            assert release.wait(10)
            if fail:
                raise RuntimeError("cleanup failed")

    with ThreadPoolExecutor(2) as pool:
        server = pool.submit(serve)
        try:
            assert started.wait(5)
            for _ in range(5):
                if lc.request(address, b"status") == b"listening":
                    break
            else:
                pytest.fail("server did not acknowledge readiness")
            assert lc.status(address)["status"] == "running"
            stop = pool.submit(lc.stop, address)
            assert shutdown.wait(5)
            assert lc.status(address)["status"] == "stopping"
            assert not stop.done()
        finally:
            release.set()
        if fail:
            with pytest.raises(lc.LifecycleError, match="not confirmed"):
                stop.result(5)
            with pytest.raises(RuntimeError, match="cleanup failed"):
                server.result(5)
        else:
            assert stop.result(5)
            with lc.channel() as successor:
                successor.bind(address)
            server.result(5)
        assert not lc.stop(address)
