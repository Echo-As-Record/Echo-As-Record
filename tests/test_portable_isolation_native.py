"""Native isolation: opt in with a trusted, non-setuid release Bubblewrap binary."""

from __future__ import annotations

import inspect
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import sysconfig
from contextlib import closing
from pathlib import Path

import pytest

from deploy.portable.isolation.jail import Lane, start_worker
from deploy.portable.isolation.policy import filter_fd

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() != "x86_64", reason="Linux x86-64 profile"
)


def test_kernel_profile_compiles():
    with filter_fd() as fd:
        assert os.fstat(fd).st_size >= 8 and os.lseek(fd, 0, os.SEEK_CUR) == 0


def test_ambiguous_resource_ownership_is_rejected(tmp_path):
    if os.getuid() == 0:
        pytest.skip("non-root launcher")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="overlap"):
        start_worker(Path("/usr/bin/true").resolve(), Lane(tmp_path, state), ("/worker",))


def _fixture_rootfs(root: Path) -> str:
    # Assemble a release-like, credential-free test rootfs. Only the selected interpreter,
    # stdlib and its declared loader/libraries, not /usr, /etc or the host site packages.
    exe = Path(sys.executable).resolve()
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    executable = root / exe.relative_to("/")
    executable.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exe, executable)
    target = root / stdlib.relative_to("/")
    shutil.copytree(
        stdlib,
        target,
        ignore=shutil.ignore_patterns(
            "site-packages",
            "dist-packages",
            "__pycache__",
            "test",
            "tests",
            "idlelib",
            "tkinter",
        ),
    )
    dyn = stdlib / "lib-dynload"
    # Only loadable modules used by this test need their non-stdlib libraries.
    for into in (exe, *dyn.glob("_socket.*.so"), *dyn.glob("select.*.so")):
        libs = subprocess.check_output(["ldd", str(into)], text=True)
        for link in re.findall(r"(?:^|\s)(/[^\s]+)\s", libs, re.MULTILINE):
            dest = root / Path(link).relative_to("/")
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(link, dest)
    # ldd's resolved absolute path may use non-default directories (e.g. relocatable
    # CPython). Place those dependencies beside the loader in standard rootfs lib dirs.
    for lib in list(root.rglob("*.so.*")):
        dest = root / "lib" / "x86_64-linux-gnu" / lib.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            os.link(lib, dest)
    for name in ("state", "grants", "tmp"):
        (root / name).mkdir()
    return str(exe)


def _probe() -> None:
    # The parent runs just this function under the unmodified interpreter in the test rootfs.
    import os
    import socket
    import sys
    import threading
    from pathlib import Path

    peer, pid, sock = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    assert not os.environ.get("EAR_TEST_DONT_INHERIT") and not Path("/proc").exists()
    assert not (peer / "credential").exists() and not Path("/etc/passwd").exists()
    assert Path("/grants/key").read_text() == "A only"
    assert set(os.listdir("/grants")) == {"key", "api"}
    for fd in range(3, 256):
        try:
            os.fstat(fd)
        except OSError:
            continue
        raise AssertionError("inherited an ambient descriptor")
    for target in ("/grants/key", "/grants/new", "/new"):
        try:
            Path(target).write_text("no")
        except OSError:
            continue
        raise AssertionError("write outside state")
    with socket.socket(socket.AF_UNIX) as client:
        client.connect("/grants/api")
        client.sendall(b"A")
        for attempt in (
            lambda: socket.socket(socket.AF_INET),
            lambda: socket.socket(socket.AF_INET6),
            lambda: socket.socket(socket.AF_UNIX).connect(str(peer / "other-socket")),
            lambda: socket.socket(socket.AF_UNIX).connect("\0" + sock),
            lambda: client.sendmsg([b"denied"]),
            lambda: os.kill(pid, 0),
            os.fork,
        ):
            try:
                attempt()
            except OSError:
                continue
            raise AssertionError("forbidden operation allowed")
    done = threading.Event()
    thread = threading.Thread(target=done.set)
    thread.start()
    thread.join()
    assert done.is_set()
    Path("/state/result").write_text("isolated")


@pytest.mark.skipif(not os.getenv("EAR_PORTABLE_BWRAP"), reason="requires release helper")
def test_native_worker_uses_only_its_declared_resources(tmp_path, monkeypatch):
    helper = Path(os.environ["EAR_PORTABLE_BWRAP"])
    root = tmp_path / "release"
    root.mkdir(mode=0o700)
    exe = _fixture_rootfs(root)
    lane = tmp_path / "a"
    lane.mkdir(mode=0o700)
    state = lane / "state"
    state.mkdir(mode=0o700)
    secret = lane / "secret"
    secret.write_text("A only")
    secret.chmod(0o600)
    other = tmp_path / "b"
    other.mkdir(mode=0o700)
    (other / "credential").write_text("not granted")
    monkeypatch.setenv("EAR_TEST_DONT_INHERIT", "private")
    with (
        closing(socket.socket(socket.AF_UNIX)) as allowed,
        closing(socket.socket(socket.AF_UNIX)) as denied,
        closing(socket.socket(socket.AF_UNIX)) as abstract,
        (other / "credential").open("rb") as ambient,
    ):
        os.set_inheritable(ambient.fileno(), True)
        name = "ear-test-" + os.urandom(16).hex()
        abstract.bind("\0" + name)
        abstract.listen(1)
        allowed.bind(str(lane / "endpoint"))
        allowed.listen(1)
        denied.bind(str(other / "other-socket"))
        denied.listen(1)
        script = inspect.getsource(_probe) + "\n_probe()\n"
        plan = Lane(root, state, (("key", secret),), (("api", lane / "endpoint"),))
        proc = start_worker(
            helper, plan, (exe, "-IS", "-c", script, str(other), str(os.getpid()), name)
        )
        try:
            assert proc.wait(timeout=10) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        allowed.settimeout(1)
        conn, _ = allowed.accept()
        with conn:
            assert conn.recv(8) == b"A"
        assert (state / "result").read_text() == "isolated"
        assert (
            secret.read_text() == "A only" and (other / "credential").read_text() == "not granted"
        )
