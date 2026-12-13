"""Native isolation: opt in with a trusted, non-setuid release Bubblewrap binary."""

from __future__ import annotations

import ctypes
import hashlib
import inspect
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import time
from contextlib import ExitStack, closing
from pathlib import Path

import httpx
import pytest

from deploy.portable.isolation import policy, rootfs
from deploy.portable.isolation.jail import Lane, start_worker
from deploy.portable.isolation.policy import filter_fd
from deploy.portable.isolation.rootfs import build_rootfs

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"),
    reason="Linux x86-64 or AArch64 profile",
)


def test_kernel_profile_compiles():
    with filter_fd() as fd:
        assert os.fstat(fd).st_size >= 8 and os.lseek(fd, 0, os.SEEK_CUR) == 0


@pytest.mark.parametrize(
    ("machine", "arch", "loader"),
    [
        ("x86_64", 0xC000003E, "/lib64/ld-linux-x86-64.so.2"),
        ("aarch64", 0xC00000B7, "/lib/ld-linux-aarch64.so.1"),
    ],
)
def test_native_abi_layout_and_resolvable_allowlist(monkeypatch, machine, arch, loader):
    monkeypatch.setattr(platform, "machine", lambda: machine)
    path, dirs = rootfs._layout()
    assert path == Path(loader)
    assert dirs == (
        Path(f"/lib/{machine}-linux-gnu"),
        Path(f"/usr/lib/{machine}-linux-gnu"),
        Path("/usr/lib"),
        path.parent,
    )
    resolve = policy._library().seccomp_syscall_resolve_name_arch
    resolve.argtypes, resolve.restype = [ctypes.c_uint32, ctypes.c_char_p], ctypes.c_int
    basic = policy._basic(arch)
    assert not set(basic).intersection({"fork", "unshare", "mount", "ptrace", "sendmsg", "recvmsg"})
    conditional = ("socket", "socketpair", "ioctl", "prlimit64", "clone", "clone3")
    numbers = [resolve(arch, name.encode("ascii")) for name in (*basic, *conditional)]
    assert min(numbers) >= 0 and len(numbers) == len(set(numbers))
    if machine == "aarch64":
        assert all(resolve(arch, name.encode("ascii")) < 0 for name in policy._X86_ONLY)


def test_unsupported_abi_never_falls_back(monkeypatch):
    monkeypatch.setattr(platform, "machine", lambda: "armv7l")
    with pytest.raises(ValueError, match="native Linux"):
        rootfs._layout()
    for arch in (0x40000028, 0x4000003E, 0x800000B7, 0):
        with pytest.raises(RuntimeError, match="native Linux"):
            policy._basic(arch)


def _kernel_probe():
    # Apply the actual exported program in a disposable native subprocess only.
    import ctypes as c
    import os
    import socket
    import sys
    import threading

    class Program(c.Structure):
        _fields_ = [("length", c.c_ushort), ("instructions", c.c_void_p)]

    fd = int(sys.argv[1])
    data = os.read(fd, 4096 * 8)
    os.close(fd)
    assert data and len(data) % 8 == 0
    instructions = c.create_string_buffer(data)
    program = Program(len(data) // 8, c.addressof(instructions))
    libc = c.CDLL(None, use_errno=True)
    assert libc.prctl(38, 1, 0, 0, 0) == 0  # PR_SET_NO_NEW_PRIVS
    assert libc.prctl(22, 2, c.byref(program), 0, 0) == 0  # PR_SET_SECCOMP, FILTER
    left, right = socket.socketpair()
    with left, right, socket.socket(socket.AF_UNIX):
        thread = threading.Thread(target=left.sendall, args=(b"ok",))
        thread.start()
        thread.join()
        assert right.recv(2) == b"ok"
        for attempt in (
            lambda: socket.socket(socket.AF_INET),
            lambda: socket.socket(socket.AF_INET6),
            lambda: left.sendmsg([b"denied"]),
            lambda: os.kill(os.getpid(), 0),
        ):
            try:
                attempt()
            except PermissionError:
                continue
            raise AssertionError("forbidden operation allowed")


def test_native_filter_enforced():
    with filter_fd() as fd:
        subprocess.run(
            [
                sys.executable,
                "-IS",
                "-c",
                inspect.getsource(_kernel_probe) + "\n_kernel_probe()",
                str(fd),
            ],
            env={},
            pass_fds=(fd,),
            check=True,
            timeout=10,
        )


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
        dest = root / "lib" / f"{platform.machine()}-linux-gnu" / lib.name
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


def test_builder_rejects_aliases_and_editable_python(tmp_path):
    python = tmp_path / "python"
    packages = python / "lib/python3.12/site-packages"
    for directory in (packages / "ear_storage", packages / "ear_llm_gateway", python / "bin"):
        directory.mkdir(mode=0o700, parents=True)
    executable = python / "bin/python3.12"
    executable.touch(mode=0o700)
    with pytest.raises(ValueError, match="canonical"):
        build_rootfs(python, python / "self")
    (packages / "editable.pth").touch()
    with pytest.raises(ValueError, match="site hooks"):
        build_rootfs(python, tmp_path / "untrusted")
    assert not (tmp_path / "untrusted").exists()
    (packages / "editable.pth").unlink()
    (packages / "app").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        build_rootfs(python, tmp_path / "linked")
    assert not (tmp_path / "linked/python/lib/python3.12/site-packages/app").exists()


def _storage_probe():
    """Executed verbatim under the release interpreter and the stock worker policy."""
    import asyncio
    import json
    import socket
    import sqlite3
    import sys
    from contextlib import closing
    from pathlib import Path

    import ear_llm_gateway
    import ear_storage
    import psycopg
    import uvicorn
    from ear_storage.health import HealthProbe
    from ear_storage.http import create_app

    assert not Path("/proc").exists() and not Path("/etc/passwd").exists()
    for package in (ear_llm_gateway, ear_storage, psycopg, uvicorn):
        assert package.__file__ is not None
        assert Path(package.__file__).is_relative_to("/python/lib/python3.12/site-packages")
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.socket(family)
        except PermissionError:
            continue
        raise AssertionError("unexpected IP access")
    state = Path("/state")
    grants = Path("/grants")
    assert set(p.name for p in grants.iterdir()) == {".s.PGSQL.5432", "lane.json", "broker.sock"}
    assert not Path(sys.argv[1]).exists()  # absolute peer credential path on the host
    with socket.socket(socket.AF_UNIX) as endpoint:
        endpoint.connect("/grants/broker.sock")
        endpoint.sendall(b"bound")
    cfg = json.loads((grants / "lane.json").read_bytes())
    dsn = cfg["dsn"]
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        assert conn.execute(
            "select current_database(), current_user, inet_server_addr()"
        ).fetchone() == (cfg["database"], cfg["role"], None)
    try:
        psycopg.connect(dsn, dbname=cfg["peer"], connect_timeout=3)
    except psycopg.OperationalError as exc:
        assert "permission denied for database" in str(exc)
    else:
        raise AssertionError("peer database available")
    with closing(sqlite3.connect("/state/journal.sqlite3")) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("CREATE TABLE probe (id integer primary key)")
        db.execute("INSERT INTO probe VALUES (1)")
        db.commit()
    app = create_app(ear_storage.StorageService(dsn), health_probe=HealthProbe(dsn))

    async def serve():
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                uds="/state/storage.sock",
                access_log=False,
                proxy_headers=False,
                log_level="critical",
                lifespan="off",
                ws="none",
                http="h11",
            )
        )

        async def shutdown(reader, writer):
            try:
                if await reader.readexactly(4) == b"stop":
                    server.should_exit = True
            finally:
                writer.close()
                await writer.wait_closed()

        async with await asyncio.start_unix_server(shutdown, path="/state/control.sock"):
            await server.serve()
        assert server.started

    asyncio.run(serve())
    (state / "finished").touch()


def _wait_storage(proc, state):
    deadline = time.monotonic() + 20
    while proc.poll() is None and time.monotonic() < deadline:
        if (state / "storage.sock").is_socket():
            return
        time.sleep(0.05)
    if (state / "stage").is_file():
        pytest.fail("isolated service failed at " + (state / "stage").read_text())
    pytest.fail("isolated service did not start")


def _stop_worker(proc):
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.skipif(
    not (os.getenv("EAR_PORTABLE_BWRAP") and os.getenv("EAR_PORTABLE_SERVICE_RELEASE")),
    reason="requires trusted Bubblewrap and unpacked native release",
)
def test_confined_stock_storage_and_private_postgres(monkeypatch):
    """Real server + two role-bound databases; no admin credential enters either jail."""
    import runpy

    from psycopg.conninfo import make_conninfo

    repo = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(repo / "deploy/account-runtime"))
    import provision_accounts as provision
    import provision_local as local

    release = Path(os.environ["EAR_PORTABLE_SERVICE_RELEASE"])
    helper = Path(os.environ["EAR_PORTABLE_BWRAP"])
    open_cluster = runpy.run_path(str(release / "cluster.py"))["open_cluster"]
    with (release / "nats/nats-server").open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    with tempfile.TemporaryDirectory(prefix="ear-uds-") as short, ExitStack() as stack:
        base = Path(short)
        pg, identity, registry, lanes, policy = [
            base / d for d in ("pg", "id", "registry", "lanes", "policy")
        ]
        for root in (pg, identity, registry, lanes, policy):
            root.mkdir(mode=0o700)
        tree = base / "tree"
        build_rootfs(release / "python", tree)
        script = (
            inspect.getsource(_storage_probe)
            + """
try:
    _storage_probe()
except BaseException as err:
    import traceback
    trace = traceback.extract_tb(err.__traceback__)
    stage = type(err).__name__ + ':' + ','.join(str(f.lineno) for f in trace)
    if isinstance(err.__context__, OSError):
        stage += ' errno:' + str(err.__context__.errno)
    open('/state/stage','w').write(stage)
    raise
"""
        )
        (tree / "service.py").write_text(script)
        instance = secrets.token_hex(16)
        admin = stack.enter_context(open_cluster(release / "postgresql", pg, instance))
        inv = provision.PortableInventory.model_validate(
            {
                "instance_id": instance,
                "nats_server_sha256": digest,
                "postgres_admin_dsn": admin,
                "postgres_socket_root": pg / "run",
                "policy_root": policy,
                "managed_runtime_directory": registry,
                "managed_runtime_resources_directory": lanes,
                "account_directory_file": identity / "accounts.json",
                "public_origin": "http://127.0.0.1:18186",
                "boundary": "native-namespace-v1",
            }
        )
        credentials = []
        for name in ("first", "second"):
            folder = lanes / name
            folder.mkdir(mode=0o700)
            lane = provision.Lane(provision._plan(folder / "plan.json", name, inv), folder)
            dsn = local._database(inv, lane, lambda: None)
            grants = local._identities(dsn, lane, lambda: None)
            credentials.append(
                (
                    folder,
                    lane.plan.name,
                    make_conninfo(dsn, host="/grants"),
                    grants["api_user"]["token"],
                )
            )
        workers = []
        for i, (folder, db, dsn, _) in enumerate(credentials):
            state = folder / "state"
            state.mkdir(mode=0o700)
            conf = folder / "lane.json"
            conf.touch(mode=0o600)
            conf.write_text(
                json.dumps(
                    {
                        "dsn": dsn,
                        "database": db,
                        "role": db + "_owner",
                        "peer": credentials[1 - i][1],
                    }
                )
            )
            endpoint = stack.enter_context(socket.socket(socket.AF_UNIX))
            endpoint.bind(str(folder / "broker.sock"))
            endpoint.listen(1)
            endpoint.settimeout(3)
            layout = Lane(
                tree,
                state,
                (("lane.json", conf),),
                (
                    (".s.PGSQL.5432", pg / "run/.s.PGSQL.5432"),
                    ("broker.sock", folder / "broker.sock"),
                ),
            )
            proc = start_worker(
                helper,
                layout,
                (
                    "/python/bin/python3.12",
                    "-IB",
                    "/service.py",
                    str(credentials[1 - i][0] / "plan.json"),
                ),
            )
            stack.callback(_stop_worker, proc)
            workers.append((proc, state, endpoint))
        for i, (proc, state, endpoint) in enumerate(workers):
            _wait_storage(proc, state)
            with endpoint.accept()[0] as peer:
                peer.settimeout(2)
                assert peer.recv(16) == b"bound"
            with httpx.Client(
                transport=httpx.HTTPTransport(uds=str(state / "storage.sock"), trust_env=False),
                base_url="http://localhost",
                trust_env=False,
                timeout=5,
            ) as client:
                assert client.get("/health/ready").status_code == 200
                for who, code in ((i, 200), (1 - i, 401)):
                    headers = {"Authorization": "Bearer " + credentials[who][3]}
                    assert client.get("/v1/identity", headers=headers).status_code == code
        for proc, state, _ in workers:
            with socket.socket(socket.AF_UNIX) as control:
                control.settimeout(2)
                control.connect(str(state / "control.sock"))
                control.sendall(b"stop")
            assert proc.wait(timeout=10) == 0 and (state / "finished").is_file()
