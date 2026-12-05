"""Real Ear Storage/Gateway HTTP and Linux sockets; no DB, broker or production I/O."""

from __future__ import annotations

import asyncio
import errno
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest
from ear_contracts import new_id
from ear_storage import backend as storage_db
from ear_storage import service as storage_backend
from ear_storage.auth import AuthenticationError, Principal, token_digest
from ear_storage.schema import WRITER_GATE

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import provision_lane as lane_service
    import provision_lane_socket as lane_socket
    from provision_accounts import Plan, write_document
    from provision_lane_socket import SocketSpec
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="requires Linux SO_PEERCRED and ACLs"
)
_ACL_ACCESS = "system.posix_acl_access"
_ACL_DEFAULT = "system.posix_acl_default"
_NO_ID = 0xFFFFFFFF
_SUBJECT = "charlie"
_API = "a" * 43
_WRITER = "w" * 43
_OTHER = "x" * 43


def _acl_bytes(*entries: tuple[int, int, int]) -> bytes:
    return struct.pack("<I" + "HHI" * len(entries), 2, *(value for row in entries for value in row))


def _access_acl(owner: int, mask: int, *users: int, group: int = 0) -> bytes:
    return _acl_bytes(
        (1, owner, _NO_ID),
        *((2, mask, uid) for uid in users),
        (4, group, _NO_ID),
        (16, mask, _NO_ID),
        (32, 0, _NO_ID),
    )


@pytest.fixture
def layout():
    with TemporaryDirectory(prefix="ear-lane-socket-", dir="/dev/shm") as temp:
        base = Path(temp)
        base.chmod(0o711)  # Traverse for a cross-UID client; no write or directory listing.
        root, shared = base / _SUBJECT, base / "shared"
        root.mkdir(mode=0o700)
        shared.mkdir(mode=0o700)
        peer = int(os.environ.get("EAR_LANE_SOCKET_TEST_SUBUID", "4242"))
        os.setxattr(shared, _ACL_ACCESS, _access_acl(7, 1, peer))
        yield root, shared, peer


def _spec(root: Path, shared: Path, peer: int, loopback: bool) -> SocketSpec:
    doc = {"version": 1, "directory": str(shared), "peer_uid": peer, "storage_loopback": loopback}
    write_document(root / "storage-socket.json", doc)
    return SocketSpec.from_document(doc, root)


def _port() -> int:
    with lane_service._listen(0) as sock:
        return sock.getsockname()[1]


def _prepare(root: Path, storage_port: int) -> Plan:
    (root / "gateway").mkdir(mode=0o700)
    (root / "identities").mkdir(mode=0o700)
    plan = Plan(
        subject=_SUBJECT,
        claim="c" * 24,
        fingerprint="f" * 64,
        binding_token=_API,
        pg_password="p" * 43,
        nats_token="n" * 43,
        storage_port=storage_port,
        gateway_port=_port(),
        nats_port=_port(),
    )
    write_document(root / "plan.json", plan.model_dump())
    write_document(
        root / "services.json",
        {
            "dsn": f"host={root}/nonexistent dbname=synthetic",
            "recording_profile": "fixture",
            "approved_base_urls": ["https://models.example.test/v1"],
        },
    )
    write_document(root / "identities" / "llm_gateway.json", {"token": _WRITER})
    write_document(root / "identities" / "recording.json", {"id": new_id()})
    return plan


@contextmanager
def _process(root: Path) -> Iterator[subprocess.Popen]:
    # A real process runs main() and installs its own SIGTERM handler. Failures
    # cannot affect an Ear deployment; the fixture replaces all external I/O.
    with subprocess.Popen([sys.executable, "-B", str(HERE / Path(__file__).name), str(root)]) as p:
        try:
            yield p
        finally:
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(5)
                    pytest.fail("lane service did not shut down")


def _wait_gateway(p: subprocess.Popen, plan: Plan) -> None:
    with httpx.Client(base_url=plan.gateway_url, timeout=0.2, trust_env=False) as client:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            assert p.poll() is None, "lane died during startup"
            try:
                if client.get("/health/live").status_code == 200:
                    return
            except httpx.ConnectError:
                pass
            sleep(0.02)
    pytest.fail("Gateway did not authenticate its writer and start")


def _identity(origin: str, token: str, uds: str | None = None) -> httpx.Response:
    with httpx.Client(
        base_url=origin,
        transport=httpx.HTTPTransport(uds=uds, trust_env=False),
        trust_env=False,
        timeout=1,
    ) as client:
        return client.get("/v1/identity", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.parametrize("mode", ["stock", "dual", "socket-only"])
def test_real_lane_service_modes(layout, mode):
    root, shared, peer = layout
    public, private = shared / f"{_SUBJECT}.sock", root / "storage-gateway.sock"
    with socket.socket() as unused_tcp:
        if mode == "socket-only":
            # An unrelated process could own this port. It cannot be the target of
            # either the UNIX listener or the stock Gateway's internal client.
            unused_tcp.bind(("127.0.0.1", 0))
            unused_tcp.listen()
            unused_tcp.setblocking(False)
            plan = _prepare(root, unused_tcp.getsockname()[1])
        else:
            plan = _prepare(root, _port())
        if mode != "stock":
            _spec(root, shared, peer, loopback=(mode == "dual"))
        with _process(root) as p:
            _wait_gateway(p, plan)
            if mode == "stock":
                assert not public.exists()
            else:
                assert stat.S_IMODE(public.stat().st_mode) == 0o620
                assert os.getxattr(public, _ACL_ACCESS) == _access_acl(6, 2, peer)
                # The owner can connect at DAC level, but is not the admitted UID.
                with pytest.raises((httpx.ReadError, httpx.RemoteProtocolError)):
                    _identity(plan.storage_url, _API, str(public))
            if mode == "socket-only":
                assert stat.S_IMODE(private.stat().st_mode) == 0o600
                with pytest.raises(OSError) as exc:
                    os.getxattr(private, _ACL_ACCESS)
                assert exc.value.errno == errno.ENODATA
                assert _identity(plan.storage_url, _API, str(private)).json() == {
                    "codec": 1,
                    "module": "api_user",
                }
                with pytest.raises(BlockingIOError):
                    unused_tcp.accept()
                # An incomplete HTTP header never reaches the Storage body timer.
                with socket.socket(socket.AF_UNIX) as idle:
                    idle.settimeout(3)
                    idle.connect(str(private))
                    idle.sendall(b"GET /v1/identity HTTP/1.1\r\nHost:")
                    assert idle.recv(4096) == b""
            else:
                assert not private.exists()
                assert _identity(plan.storage_url, _API).status_code == 200
                assert _identity(plan.storage_url, _OTHER).status_code == 401
        assert p.returncode == 0
    assert not public.exists() and not private.exists()


def test_cross_uid_acl_and_storage_auth(layout):
    # Opt in with the first UID/GID of an allocated subordinate range. The
    # server stays in its host namespace; only disposable clients enter userns.
    subuid = os.environ.get("EAR_LANE_SOCKET_TEST_SUBUID")
    if subuid is None:
        pytest.skip("set EAR_LANE_SOCKET_TEST_SUBUID to an allocated subordinate UID")
    subgid = os.environ.get("EAR_LANE_SOCKET_TEST_SUBGID", subuid)
    root, shared, peer = layout
    public = shared / f"{_SUBJECT}.sock"
    plan = _prepare(root, _port())
    _spec(root, shared, peer, loopback=False)

    def request(uid: int, token: str, *, path: Path = public):
        return subprocess.run(
            [
                "/usr/bin/unshare",
                "--map-root-user",
                f"--map-users=4242:{subuid}:2",
                f"--map-groups=4242:{subgid}:2",
                "/usr/bin/setpriv",
                "--reuid",
                str(uid),
                "--regid",
                str(uid),
                "--clear-groups",
                "/usr/bin/curl",
                "--unix-socket",
                str(path),
                "--noproxy",
                "*",
                "--max-time",
                "2",
                "--silent",
                "--write-out",
                "\n%{http_code}",
                "--header",
                f"Authorization: Bearer {token}",
                plan.storage_url + "/v1/identity",
            ],
            timeout=5,
            capture_output=True,
            text=True,
        )

    with _process(root) as p:
        _wait_gateway(p, plan)
        valid = request(4242, _API)
        assert valid.returncode == 0 and valid.stdout == '{"codec":1,"module":"api_user"}\n200'
        invalid = request(4242, _OTHER)
        assert invalid.returncode == 0 and invalid.stdout.endswith("\n401")
        assert request(4243, _API).returncode == 7  # Directory/socket DAC denies the stranger.
        # Deliberately add the stranger at DAC level, only in the fixture. The
        # kernel UID check must still reject it before even a valid bearer is read.
        os.setxattr(shared, _ACL_ACCESS, _access_acl(7, 1, peer, peer + 1))
        os.setxattr(public, _ACL_ACCESS, _access_acl(6, 2, peer, peer + 1))
        rejected = request(4243, _API)
        assert rejected.returncode in (52, 56) and rejected.stdout == "\n000"
        assert request(4242, _API).returncode == 0
    assert p.returncode == 0 and not public.exists()


def test_unsafe_spec_does_not_fall_back_to_loopback(layout):
    root, shared, peer = layout
    plan = _prepare(root, _port())
    path = root / "storage-socket.json"
    write_document(
        path,
        {"version": 1, "directory": str(shared), "peer_uid": peer, "storage_loopback": True},
    )
    path.chmod(0o644)
    with _process(root) as p:
        assert p.wait(5) == 1
    assert not (shared / f"{_SUBJECT}.sock").exists()
    with pytest.raises(httpx.ConnectError):
        _identity(plan.storage_url, _API)


@pytest.mark.parametrize("kind", ["file", "symlink", "stale", "live"])
def test_preexisting_name_never_replaced(layout, kind):
    root, shared, peer = layout
    spec = _spec(root, shared, peer, loopback=False)
    public = shared / f"{_SUBJECT}.sock"
    with socket.socket(socket.AF_UNIX) as other:
        if kind == "file":
            public.write_bytes(b"foreign")
        elif kind == "symlink":
            public.symlink_to(root / "missing")
        else:
            other.bind(str(public))
            if kind == "stale":
                other.close()
            else:
                other.listen()
        before = public.lstat()
        with pytest.raises(OSError) as exc, spec.listen(_SUBJECT):
            pytest.fail("opened a foreign path")
        assert exc.value.errno == errno.EADDRINUSE
        after = public.lstat()
        assert (before.st_dev, before.st_ino, before.st_mode) == (
            after.st_dev,
            after.st_ino,
            after.st_mode,
        )
        if kind == "file":
            assert public.read_bytes() == b"foreign"
        elif kind == "symlink":
            assert public.readlink() == root / "missing"


@pytest.mark.parametrize("problem", ["wrong-peer", "group-execute", "default-acl"])
def test_rejects_directory_acl_even_with_correct_mode(layout, problem):
    root, shared, peer = layout
    spec = _spec(root, shared, peer, loopback=False)
    if problem == "wrong-peer":
        os.setxattr(shared, _ACL_ACCESS, _access_acl(7, 1, peer + 1))
    elif problem == "group-execute":
        os.setxattr(shared, _ACL_ACCESS, _access_acl(7, 1, peer, group=1))
    else:
        os.setxattr(
            shared, _ACL_DEFAULT, _acl_bytes((1, 7, _NO_ID), (4, 0, _NO_ID), (32, 0, _NO_ID))
        )
    assert stat.S_IMODE(shared.stat().st_mode) == 0o710
    with pytest.raises(ValueError, match="unsafe Storage socket directory"), spec.listen(_SUBJECT):
        pytest.fail("accepted an unsafe directory ACL")
    assert not (shared / f"{_SUBJECT}.sock").exists()


def test_cleanup_only_own_inode(layout):
    root, shared, peer = layout
    spec = _spec(root, shared, peer, loopback=False)
    public = shared / f"{_SUBJECT}.sock"
    with spec.listen(_SUBJECT):
        public.unlink()
        public.write_bytes(b"not owned by this listener")
    assert public.read_bytes() == b"not owned by this listener"


def test_graceful_restart_and_abrupt_death_fail_closed(layout):
    root, shared, peer = layout
    plan = _prepare(root, _port())
    _spec(root, shared, peer, loopback=True)
    public = shared / f"{_SUBJECT}.sock"
    with _process(root) as first:
        _wait_gateway(first, plan)
        pinned = os.open(public, os.O_PATH | os.O_NOFOLLOW)
    try:
        assert first.returncode == 0 and not public.exists()
        with _process(root) as second:
            _wait_gateway(second, plan)
            assert public.stat().st_ino != os.fstat(pinned).st_ino
            with socket.socket(socket.AF_UNIX) as stale:
                with pytest.raises(OSError) as exc:
                    stale.connect(f"/proc/self/fd/{pinned}")
                assert exc.value.errno == errno.ECONNREFUSED
            second.kill()
            assert second.wait(5) == -signal.SIGKILL
        inode = public.stat().st_ino
        with socket.socket(socket.AF_UNIX) as stale:
            with pytest.raises(OSError) as exc:
                stale.connect(str(public))
            assert exc.value.errno == errno.ECONNREFUSED
        with _process(root) as blocked:
            assert blocked.wait(5) == 1
        assert public.stat().st_ino == inode
        with pytest.raises(httpx.ConnectError):
            _identity(plan.storage_url, _API)
    finally:
        os.close(pinned)


def _fixture_main() -> int:
    # Keep real StorageService, its authenticated client and HTTP app; replace
    # only external resources. Authorization still enters through bearer + digest.
    @contextmanager
    def connection(_dsn):
        def execute(sql, params=None):
            if sql in (
                "SELECT pg_advisory_xact_lock(%s)",
                "SELECT pg_advisory_xact_lock_shared(%s)",
            ):
                assert params == (WRITER_GATE,)
            else:
                assert sql == "SELECT 1 FROM storage.registry LIMIT 1" and params is None
            return SimpleNamespace(fetchone=lambda: (1,))

        yield SimpleNamespace(execute=execute, transaction=nullcontext)

    def authenticate(_conn, digest):
        module = {token_digest(_API): "api_user", token_digest(_WRITER): "llm_gateway"}.get(digest)
        if module is None:
            raise AuthenticationError("invalid credentials")
        return Principal(new_id(), module, frozenset(), frozenset())

    async def wait_for_shutdown(_store):
        await asyncio.Future()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(storage_db, "connection", connection)
        patch.setattr(storage_db, "check_schema", lambda _conn: None)
        patch.setattr(storage_backend, "connection", connection)
        patch.setattr(storage_backend, "check_schema", lambda _conn: None)
        patch.setattr(storage_backend, "authenticate", authenticate)
        patch.setattr(lane_service, "RelayStore", lambda _dsn, _broker: None)
        patch.setattr(lane_service, "run_relay", wait_for_shutdown)
        patch.setattr(lane_socket, "_CONNECTION_SECONDS", 1)
        return lane_service.main()


if __name__ == "__main__":
    raise SystemExit(_fixture_main())
