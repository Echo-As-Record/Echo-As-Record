"""Isolated extension transport controls. Kernel variant uses an unprivileged userns."""

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import managed_module_tick as modules
finally:
    sys.path.pop(0)


def binding(**kw):
    values = dict(
        subject="alpha",
        module_id="new_gps",
        worker_uid=30002,
        socket_path="/endpoint/tick",
        permit_token="a" * 43,
    )
    return modules.Binding.model_validate(values | kw)


@pytest.mark.parametrize(
    "field,value",
    [
        ("module_id", "../x"),
        ("socket_path", "/tmp/../socket"),
        ("permit_token", "short"),
        ("worker_uid", 0),
    ],
)
def test_invalid_binding(field, value):
    with pytest.raises(ValidationError):
        binding(**{field: value})


def test_binding_scope_and_ledger(tmp_path):
    for change in (
        {"module_id": "location_upload"},
        {"subject": "beta"},
        {"worker_uid": 30003},
        {"permit_token": "x" * 43},
    ):
        with pytest.raises(ValidationError):
            modules.Extensions(bindings=(binding(), binding(**change)))
    with pytest.raises(ValueError):
        modules._ledger(None)
    modules.init_ledger(tmp_path)
    op = "a" * 32
    assert modules._reserve(tmp_path, "alpha:new_gps", op)
    with pytest.raises(ValueError):
        modules.init_ledger(tmp_path)
    assert not modules._reserve(tmp_path, "alpha:new_gps", "b" * 32)
    with pytest.raises(ValueError):
        modules._reserve(tmp_path, "alpha:new_gps", "b" * 32, release=True)
    assert modules.dispatch(tmp_path, binding(), "http://127.0.0.1:1", lambda: True) == "unknown"
    assert modules._reserve(tmp_path, "alpha:new_gps", op, release=True)
    assert (
        modules.dispatch(tmp_path, binding(), "http://127.0.0.1:1", lambda: False) == "not_admitted"
    )


@pytest.mark.skipif(
    os.getenv("EAR_RUN_MODULE_PEER_TESTS") != "1", reason="requires unshare --map-auto on Linux"
)
def test_kernel_peers_and_lost_reply():
    subprocess.run(
        [
            "unshare",
            "--map-auto",
            "--map-root-user",
            "--",
            sys.executable,
            "-B",
            str(Path(__file__).resolve()),
            "kernel",
        ],
        check=True,
        timeout=30,
    )


def _kernel():
    # Import all runtime dependencies before entering the disposable filesystem.
    socket.getaddrinfo("127.0.0.1", 1)
    "x".encode("idna")
    "x".encode("iso-8859-1")
    http = HTTPServer(("127.0.0.1", 0), _Permit)
    origin = "http://127.0.0.1:" + str(http.server_port)
    S, W = 30001, 30002
    with tempfile.TemporaryDirectory() as path:
        # Disposable new root: private settings verifies EVERY parent. In a
        # userns the original host / would correctly fail its UID check.
        root = Path(path)
        root.chmod(0o755)
        for name, uid, gid, mode in [("owner", S, S, 0o700), ("endpoint", W, S, 0o750)]:
            p = root / name
            p.mkdir()
            os.chown(p, uid, gid)
            p.chmod(mode)

        def drop(uid, gid):
            os.chroot(root)
            os.chdir("/")
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)

        def start(fn):
            pid = os.fork()
            if pid == 0:
                signal.alarm(12)  # Do not strand a fixture child if an assertion failed upstream.
                try:
                    fn()
                except BaseException:
                    import traceback

                    traceback.print_exc()
                    os._exit(2)
                os._exit(0)
            return pid

        def authority():
            # Two valid host admits and one disabled attempt. The real API
            # authorization is covered elsewhere; this is a transport fixture.
            for _ in range(4):
                http.handle_request()

        ready, write = os.pipe()

        def worker():
            drop(W, S)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind("/endpoint/tick")
                os.chmod("/endpoint/tick", 0o660)
                listener.listen(4)
                os.write(write, b"1")
                with pytest.raises(PermissionError):
                    Path("/owner/managed-module-pending.json").read_bytes()

                def complete(ticket):
                    assert set(ticket) == {"operation", "expires", "proof"}
                    assert len(ticket["proof"]) == 64 and "a" * 43 not in json.dumps(ticket)
                    Path("/endpoint/effect").write_bytes(b"ok")
                    return "done"

                def lost(_ticket):
                    with Path("/endpoint/effect").open("ab") as f:
                        f.write(b"?")
                    raise RuntimeError("unknown after effect")

                # An unrelated UID with the socket's traversal/group permission
                # still cannot wake the package; SO_PEERCRED must identify S.
                modules.serve_once(
                    listener,
                    subject="alpha",
                    module_id="new_gps",
                    scheduler_uid=S,
                    permit=lambda: pytest.fail("unverified caller"),
                    tick=lambda _: pytest.fail("wrong caller"),
                )
                # The first host permit is valid but the worker's fresh check revokes it.
                modules.serve_once(
                    listener,
                    subject="alpha",
                    module_id="new_gps",
                    scheduler_uid=S,
                    permit=lambda: False,
                    tick=lambda _: pytest.fail("denied tick"),
                )
                modules.serve_once(
                    listener,
                    subject="alpha",
                    module_id="new_gps",
                    scheduler_uid=S,
                    permit=lambda: True,
                    tick=complete,
                )
                with pytest.raises(RuntimeError):
                    modules.serve_once(
                        listener,
                        subject="alpha",
                        module_id="new_gps",
                        scheduler_uid=S,
                        permit=lambda: True,
                        tick=lost,
                    )

        def host():
            drop(S, S)
            owner = Path("/owner")
            modules.init_ledger(owner)
            assert (
                modules.dispatch(owner, binding(permit_token="z" * 43), origin, lambda: True)
                == "not_admitted"
            )
            assert modules.dispatch(owner, binding(), origin, lambda: True) == "not_admitted"
            assert modules.dispatch(owner, binding(), origin, lambda: True) == "done"
            assert modules.dispatch(owner, binding(), origin, lambda: True) == "unknown"

        def recovered():
            drop(S, S)
            assert modules.dispatch(Path("/owner"), binding(), origin, lambda: True) == "unknown"

        def unrelated():
            drop(30003, S)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.connect("/endpoint/tick")
                assert s.recv(1) == b""

        server = start(authority)
        w = start(worker)
        assert os.read(ready, 1) == b"1"
        assert os.waitpid(start(unrelated), 0)[1] == 0
        h = start(host)
        for pid in (h, w, server):
            assert os.waitpid(pid, 0)[1] == 0
        h = start(recovered)
        assert os.waitpid(h, 0)[1] == 0
        assert (root / "endpoint/effect").read_bytes() == b"ok?"


class _Permit(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path == "/v1/module-worker/permit"
        allowed = self.headers["Authorization"] == "Bearer " + "a" * 43
        self.send_response(200)
        self.end_headers()
        self.wfile.write(
            json.dumps({"subject": "alpha", "module_id": "new_gps", "enabled": allowed}).encode()
        )

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    _kernel()
