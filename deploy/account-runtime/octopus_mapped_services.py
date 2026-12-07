"""Split C32 services; no provisioning, deployment or host Gateway.

Host argv (SystemdServices.argv override): PYTHON -E -s -B THIS_FILE HOST_ROOT
or THIS_FILE host HOST_ROOT. HOST_ROOT is the existing absolute Lane control
root; only plan/services, recording identity and optional storage-socket spec
are read. The mapped launcher registers THIS_FILE gateway SUBJECT (no tokens).
Only initial provisioning may select gateway SUBJECT --initialize. Normal
restarts/resume MUST omit --initialize; even an empty directory then fails closed.
Its exact binds are /ear-c32/profile RO, /ear-c32/writer RO and
/ear-c32/journal RW. profile/profile.json is the stock account profile;
writer/writer.json has version, subject, storage_url, gateway_port,
storage_token and approved_base_urls. Neither CLI nor environment carries tokens.

The journal directory must initially be EMPTY. Retain gateway.lock AND
journal.receipt.json forever, together with journal.sqlite3 and its sidecars.
Missing/mismatched receipts, even after a crash during first construction, are
unknown outcomes, not permission to initialize/adopt a database. Never delete
these files to recover a deployment. Directory/mount/code identity and stopping
old services before cutover remain trusted launcher/backend responsibilities.
Ports bind exclusively before any replay; only after recovery do we listen.

Stock Journal needs /proc/self/fd for SQLite. The launcher supplies a new,
read-only procfs belonging ONLY to its private PID namespace, never a host proc
projection. This entrypoint checks proc-fd identity before first journal writes.
Synthetic service tests alone are not a namespace readiness claim.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import signal
import socket
import stat
import sys
from collections.abc import Callable, Coroutine, Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import uvicorn
from ear_api.interaction_paths import _directory, require_private_settings_root
from octopus_mapped_launcher import GATEWAY_STOP, GATEWAY_STOPPED
from provision_lane_socket import SocketSpec, _Server, socket_http_protocol

if TYPE_CHECKING:
    from provision_accounts import Lane

_ERROR = "mapped services unavailable"
_ROOT = Path("/ear-c32")
_DB = "journal.sqlite3"
_LOCK = "gateway.lock"
_RECEIPT = "journal.receipt.json"
_SIDECARS = tuple(_DB + suffix for suffix in ("-wal", "-shm", "-journal"))
_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError(_ERROR)


def _absolute(value: str) -> Path:
    root = Path(value)
    _require(root.is_absolute() and str(root) == value and ".." not in root.parts)
    _require(bool(root.name))
    return root


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _private(info: os.stat_result, *, directory: bool = False) -> None:
    _require((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode))
    _require(info.st_uid == os.geteuid() and info.st_gid == os.getegid())
    _require(stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600))
    if not directory:
        _require(info.st_nlink == 1)


def _decode(raw: bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            _require(key not in result)
            result[key] = value
        return result

    data = json.loads(raw, object_pairs_hook=unique)
    _require(type(data) is dict)
    return data


def _read(directory: int, name: str) -> dict:
    fd = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=directory)
    try:
        before = os.fstat(fd)
        _private(before)
        _require(before.st_dev == os.fstat(directory).st_dev and before.st_size <= 65536)
        raw = os.read(fd, 65537)
        after = os.fstat(fd)
        # Reading may legitimately advance atime (including on relatime mounts).
        fields = (
            "st_dev",
            "st_ino",
            "st_uid",
            "st_gid",
            "st_mode",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
        _require(all(getattr(before, key) == getattr(after, key) for key in fields))
        _require(len(raw) == before.st_size)
        _require(
            _identity(before) == _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
        )
        return _decode(raw)
    finally:
        os.close(fd)


def _write_new(directory: int, name: str, value: dict) -> None:
    # O_EXCL, never replace/repair a partial crash receipt.
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory)
    try:
        _private(os.fstat(fd))
        raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
        with os.fdopen(os.dup(fd), "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    finally:
        os.close(fd)
    os.fsync(directory)


def _files(directory: int, *, database: bool) -> os.stat_result | None:
    _require(set(os.listdir(directory)) <= {_LOCK, _RECEIPT, _DB, *_SIDECARS})
    found = None
    for name in (_DB, *_SIDECARS):
        try:
            fd = os.open(name, os.O_RDONLY | _FLAGS, dir_fd=directory)
        except FileNotFoundError:
            _require(name != _DB or not database)
            continue
        try:
            info = os.fstat(fd)
            _private(info)
            _require(info.st_dev == os.fstat(directory).st_dev)
            _require(
                _identity(info) == _identity(os.stat(name, dir_fd=directory, follow_symlinks=False))
            )
            if name == _DB:
                _require(info.st_size >= 100 and os.read(fd, 16) == b"SQLite format 3\x00")
                found = info
        finally:
            os.close(fd)
    return found


@contextmanager
def open_journal(root: Path, subject: str, *, initialize: bool = False) -> Iterator[Any]:
    """Stock Journal, fenced by durable lock and inode receipt; never adopt unknowns.

    Nonblocking flock is held until Journal.close completes. Its own DB flock
    also excludes an old stock service, independently of this wrapper's lock.
    """
    from ear_llm_gateway.journal import Journal

    _absolute(str(root))
    _require(bool(_SUBJECT.fullmatch(subject)))
    with _directory(root, trusted_parents=True) as directory:
        parent = os.fstat(directory)
        _private(parent, directory=True)
        names = set(os.listdir(directory))
        fresh = not names
        # Resume must not recreate even a wholly emptied journal directory.
        # The trusted backend may grant initialize ONLY during first provision.
        _require(not fresh or initialize)
        if not fresh:
            _require(_LOCK in names and _RECEIPT in names)
            _files(directory, database=True)
        flags = os.O_RDWR | _FLAGS | (os.O_CREAT | os.O_EXCL if fresh else 0)
        fd = os.open(_LOCK, flags, 0o600, dir_fd=directory)
        try:
            lock = os.fstat(fd)
            _private(lock)
            _require(lock.st_dev == parent.st_dev)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            binding = {"version": 1, "subject": subject}
            if fresh:
                # Persist evidence BEFORE Journal can create or modify any file.
                raw = json.dumps(binding, sort_keys=True).encode()
                _require(os.write(fd, raw) == len(raw))
                os.fsync(fd)
                os.fsync(directory)
            else:
                _require(_read(directory, _LOCK) == binding)
            expected = {
                **binding,
                "directory": list(_identity(parent)),
                "lock": list(_identity(lock)),
            }
            if not fresh:
                database = _files(directory, database=True)
                assert database is not None
                expected["database"] = list(_identity(database))
                _require(_read(directory, _RECEIPT) == expected)
            # A second, separate flock on the DB is implemented by stock Journal.
            # No gateway.sqlite3, no fall-back path and no chmod of existing files.
            with closing(Journal(str(root / _DB))) as journal:
                database = _files(directory, database=True)
                assert database is not None
                if fresh:
                    expected["database"] = list(_identity(database))
                    _write_new(directory, _RECEIPT, expected)
                _require(_read(directory, _RECEIPT) == expected)
                _require(list(_identity(database)) == expected["database"])
                _require(_identity(root.stat(follow_symlinks=False)) == _identity(parent))
                _require(
                    _identity(os.stat(_LOCK, dir_fd=directory, follow_symlinks=False))
                    == _identity(lock)
                )
                yield journal
        finally:
            # Do not unlink: this inode and its receipt are the restart fence.
            os.close(fd)


def _listen(port: int) -> socket.socket:
    # Do not set SO_REUSEADDR/SO_REUSEPORT. In particular, two REUSEADDR
    # sockets can both bind before either listens: that would admit two replay
    # writers during startup. TIME_WAIT fails closed; _DrainingServices retries
    # after 65s (> its 60s start-limit window), including old non-reuse sockets.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", port))
        return sock
    except BaseException:
        sock.close()
        raise


def _server(app, *, peers: dict[str, int] | None = None) -> _Server:
    return _Server(
        uvicorn.Config(
            app,
            http=socket_http_protocol(peers) if peers else "auto",
            ws="none",
            workers=1,
            log_level="critical",
            access_log=False,
            proxy_headers=False,
            lifespan="off",
            timeout_graceful_shutdown=None,
            limit_concurrency=64,
            backlog=32 if peers else 2048,
        )
    )


@contextmanager
def _stop_event(provided: asyncio.Event | None) -> Iterator[asyncio.Event]:
    stopping = provided if provided is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    previous = {}
    try:
        if provided is None:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous[signum] = signal.getsignal(signum)
                loop.add_signal_handler(signum, stopping.set)
        yield stopping
    finally:
        for signum, handler in previous.items():
            loop.remove_signal_handler(signum)
            signal.signal(signum, handler)


async def _owned(coro: Coroutine[Any, Any, None], stopping: asyncio.Event) -> None:
    """Cancellation is a stop request, NOT cancellation of admitted/threaded work."""
    task = asyncio.create_task(coro)
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        stopping.set()
        # Includes repeated cancellation while draining. Resources live INSIDE
        # task, so no ExitStack can close a journal beneath a live to_thread.
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if not task.cancelled():
            task.exception()  # Retrieve any shutdown error; preserve cancellation.
        raise


async def _supervise(
    server: _Server,
    sockets: list,
    stopping: asyncio.Event,
    relay=None,
    *,
    on_ready: Callable[[], None] | None = None,
) -> None:
    serving = asyncio.create_task(server.serve(sockets=sockets))
    signal_wait = asyncio.create_task(stopping.wait())
    pumping = None
    try:
        async with asyncio.timeout(4):
            while not server.started:
                if stopping.is_set():
                    return
                if serving.done():
                    await serving
                    raise RuntimeError(_ERROR)
                await asyncio.sleep(0.01)
        if on_ready is not None and not stopping.is_set():
            _require(not serving.done())
            _require(bool(server.servers) and all(s.is_serving() for s in server.servers))
            _require(
                all(s.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) == 1 for s in sockets)
            )
            on_ready()
        if relay is not None:
            pumping = asyncio.create_task(relay())
        watched = [serving, signal_wait, *([pumping] if pumping is not None else [])]
        done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
        if stopping.is_set():
            return
        for task in done:
            if task is not signal_wait:
                await task  # Surface failure without rendering its text in the CLI.
                raise RuntimeError(_ERROR)
    finally:
        stopping.set()
        server.should_exit = True
        failed = False
        if on_ready is not None:
            for listener in getattr(server, "servers", ()):
                try:
                    listener.close()
                except Exception:
                    failed = True  # One failed close must not skip other listeners or drain.
        signal_wait.cancel()  # Event wait only; NEVER a writer, server or relay.
        results = await asyncio.gather(
            serving,
            signal_wait,
            *([pumping] if pumping is not None else []),
            return_exceptions=True,
        )
        # Uvicorn may exit shutdown BEFORE _wait_tasks_to_complete (e.g. a
        # listener/socket close error). serve() ending is NOT proof of drain.
        # The Gateway admission fence is already closed by stopping.set().
        state = getattr(server, "server_state", None)
        if state is not None:
            for connection in list(state.connections):
                try:
                    connection.shutdown()  # Closes idle connections; lets active work finish.
                except Exception:
                    failed = True
            while state.tasks:
                await asyncio.gather(*list(state.tasks), return_exceptions=True)
        if failed or any(isinstance(r, BaseException) for r in (results[0], *results[2:])):
            raise RuntimeError(_ERROR) from None


async def serve(
    lane: Lane, *, storage_socket: SocketSpec | None = None, stopping: asyncio.Event | None = None
) -> None:
    """Host Storage + stock relay only. No profile/spool/journal/Gateway access."""
    from ear_storage import StorageService
    from ear_storage.health import HealthProbe
    from ear_storage.http import create_app as storage_app
    from ear_storage.recording_publish import RecordingPublishPolicy
    from ear_storage.relay import RelayStore, run_relay
    from provision_accounts import read_document
    from provision_local import relay_config

    async def body(stop):
        if stop.is_set():
            return
        _absolute(str(lane.root))
        require_private_settings_root(lane.root)
        _require(lane.root.name == lane.plan.subject)
        services = read_document(lane.root / "services.json")
        publisher = read_document(lane.root / "identities" / "recording.json")
        _require(services is not None and publisher is not None)
        assert services is not None and publisher is not None
        broker = relay_config(lane)
        with ExitStack() as stack:
            sockets, peers = [], {}
            if storage_socket is not None:
                unix = stack.enter_context(storage_socket.listen(lane.plan.subject))
                sockets.append(unix.sock)
                peers[unix.address] = unix.peer_uid
            if storage_socket is None or storage_socket.storage_loopback:
                sockets.append(stack.enter_context(_listen(lane.plan.storage_port)))
            service = StorageService(
                services["dsn"],
                relay_config=broker,
                recording_publish_policy=RecordingPublishPolicy(
                    publisher["id"],
                    services["recording_profile"],
                ),
            )
            server = _server(
                storage_app(
                    service,
                    health_probe=HealthProbe(services["dsn"], broker),
                ),
                peers=peers,
            )
            store = RelayStore(services["dsn"], broker)

            async def pump():
                # Stock run_relay itself uses to_thread for DB writes. Drain one
                # full batch + publisher.close; never cancel it at shutdown.
                while not stop.is_set():
                    result = await run_relay(store, once=True)
                    with suppress(TimeoutError):
                        await asyncio.wait_for(stop.wait(), 0.25 if result.delivered else 1)

            await _supervise(server, sockets, stop, pump)

    with _stop_event(stopping) as stop:
        await _owned(body(stop), stop)


def _writer_config(directory: int, subject: str) -> dict:
    from ear_llm_gateway.account_profile import validate_model_base_url

    data = _read(directory, "writer.json")
    _require(
        set(data)
        == {
            "version",
            "subject",
            "storage_url",
            "gateway_port",
            "storage_token",
            "approved_base_urls",
        }
    )
    _require(type(data["version"]) is int and data["version"] == 1)
    _require(bool(_SUBJECT.fullmatch(subject)) and data["subject"] == subject)
    port, url = data["gateway_port"], data["storage_url"]
    _require(type(port) is int and 1024 <= port <= 65535)
    _require(type(url) is str and bool(re.fullmatch(r"http://127\.0\.0\.1:[0-9]{4,5}", url)))
    storage_port = int(url.rsplit(":", 1)[1])
    _require(1024 <= storage_port <= 65535 and storage_port != port)
    _require(url == f"http://127.0.0.1:{storage_port}")
    _require(type(data["storage_token"]) is str and bool(_TOKEN.fullmatch(data["storage_token"])))
    bases = data["approved_base_urls"]
    _require(type(bases) is list and bool(bases) and all(type(b) is str for b in bases))
    _require(len(set(bases)) == len(bases))
    for base in bases:
        validate_model_base_url(base)
    return data


@contextmanager
def _mapped_roots() -> Iterator[tuple[Path, Path, int]]:
    # Mapping, bundle pins and network policy are attested by the launcher. Check
    # fixed paths, private ownership and RO/RW posture again at point of use.
    _require(os.getresuid() == (10001,) * 3 and os.getresgid() == (10001,) * 3)
    _require(os.getgroups() == [])
    with ExitStack() as stack:
        descriptors = []
        for name, read_only in (("profile", True), ("journal", False), ("writer", True)):
            fd = stack.enter_context(_directory(_ROOT / name, trusted_parents=True))
            _private(os.fstat(fd), directory=True)
            _require(bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY) == read_only)
            descriptors.append(fd)
        _require(len({_identity(os.fstat(fd)) for fd in descriptors}) == 3)
        yield _ROOT / "profile" / "profile.json", _ROOT / "journal", descriptors[2]


def _gateway_ready(subject: str, root: Path, journal: Any) -> None:
    """Emit ONE bounded frame on the original private stdout, after recovery/listen."""
    journal._validate_files()  # Stock connection still owns these actual DB/sidecar inodes.
    with _directory(root, trusted_parents=True) as directory:
        parent = os.fstat(directory)
        database = _files(directory, database=True)
        assert database is not None
        lock = os.stat(_LOCK, dir_fd=directory, follow_symlinks=False)
        _private(lock)
        identity = _identity(database)
        _require(identity == journal._identity == _identity(os.fstat(journal._fd)))
        _require(_identity(parent) == journal._parent_identity)
        binding = {"version": 1, "subject": subject}
        _require(_read(directory, _LOCK) == binding)
        _require(
            _read(directory, _RECEIPT)
            == binding
            | {
                "directory": list(_identity(parent)),
                "lock": list(_identity(lock)),
                "database": list(identity),
            }
        )
    _require(bool(_SUBJECT.fullmatch(subject)) and os.getpid() > 1)
    frame = (
        json.dumps(
            {
                **binding,
                "pid": os.getpid(),
                "journal_device": identity[0],
                "journal_inode": identity[1],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("ascii")
    _require(len(frame) <= 512)
    _require(os.write(1, frame) == len(frame))


class _GatewayAdmission:
    """Loop-local admission fence; requests already passed through are never cancelled."""

    def __init__(self, app, stopping: asyncio.Event):
        self.app, self.stopping = app, stopping

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and self.stopping.is_set():
            from ear_llm_gateway.http import failure

            return await failure(503, "gateway_stopping")(scope, receive, send)
        # No await between checking the fence and admitting to the stock app.
        await self.app(scope, receive, send)


@contextmanager
def _gateway_control(stopping: asyncio.Event) -> Iterator[list[bool]]:
    """Bounded, one-shot private stdin protocol. EOF/errors fail closed AND drain.

    No thread blocked in readline; stop during construction/recovery also works.
    Keep checking until EOF so trailing commands cannot become a second request.
    The launcher and PID 1 do not read this pipe or select a target process.
    """
    for fd in (0, 1):
        _require(stat.S_ISFIFO(os.fstat(fd).st_mode))
    loop = asyncio.get_running_loop()
    blocking = os.get_blocking(0)
    os.set_blocking(0, False)
    valid = [False]
    frame = bytearray()

    def read():
        try:
            chunk = os.read(0, len(GATEWAY_STOP) + 1)
            if not chunk:
                _require(valid[0])
                loop.remove_reader(0)
                return
            frame.extend(chunk)
            _require(GATEWAY_STOP.startswith(frame))
            if frame == GATEWAY_STOP:
                valid[0] = True
                stopping.set()
        except Exception:
            valid[0] = False
            loop.remove_reader(0)
            stopping.set()

    try:
        loop.add_reader(0, read)
        yield valid
    finally:
        loop.remove_reader(0)
        os.set_blocking(0, blocking)


async def _controlled_gateway(subject: str, *, initialize: bool) -> None:
    with _stop_event(None) as stop, _gateway_control(stop) as valid:
        await serve_gateway(subject, initialize=initialize, stopping=stop)
        # This runs AFTER _owned has joined ASGI/thread work and ExitStack has
        # closed the writer, journal and socket. EOF alone is NOT a success ack.
        _require(valid[0])
        _require(os.write(1, GATEWAY_STOPPED) == len(GATEWAY_STOPPED))


async def serve_gateway(
    subject: str, *, initialize: bool = False, stopping: asyncio.Event | None = None
) -> None:
    """Mapped-only, one worker, stock profile/Gateway/Journal and pre-listen recovery."""
    # Lazy: the host entrypoint never even needs to compose these objects.
    from ear_llm_gateway import Gateway
    from ear_llm_gateway.account_profile import AccountProfileProvider
    from ear_llm_gateway.http import create_app
    from ear_storage_client.remote import RemoteStorageClient

    async def body(stop):
        if stop.is_set():
            return
        with ExitStack() as stack:
            profile, journal_root, writer_fd = stack.enter_context(_mapped_roots())
            config = _writer_config(writer_fd, subject)
            # Stock Journal's SQLite path requires a real proc-fd projection.
            # Detect an incompatible launcher BEFORE burning first-run evidence.
            _require(
                _identity(os.stat(f"/proc/self/fd/{writer_fd}")) == _identity(os.fstat(writer_fd))
            )
            # Exclusive bind before any replay excludes an old listener. _listen
            # binds but does NOT listen; uvicorn only listens after recovery.
            listener = stack.enter_context(_listen(config["gateway_port"]))
            journal = stack.enter_context(
                open_journal(journal_root, subject, initialize=initialize)
            )
            provider = AccountProfileProvider(
                profile_file=profile,
                approved_base_urls=tuple(config["approved_base_urls"]),
            )
            # RemoteStorageClient authenticates during construction. Keep the
            # signal loop responsive, but shield/join that thread as well.
            writer = stack.enter_context(
                await asyncio.to_thread(
                    RemoteStorageClient,
                    config["storage_token"],
                    config["storage_url"],
                    module="llm_gateway",
                    timeout=35,
                )
            )
            gateway = await asyncio.to_thread(
                Gateway,
                callers=lambda token: RemoteStorageClient(token, config["storage_url"], timeout=35),
                writer=writer,
                provider=provider,
                journal=journal,
                aliases={"default": "default"},
            )
            while not stop.is_set():
                batch = await asyncio.to_thread(gateway.recover_batch, limit=100)
                if not batch.processed:
                    break
            if not stop.is_set():
                await _supervise(
                    _server(_GatewayAdmission(create_app(gateway), stop)),
                    [listener],
                    stop,
                    on_ready=lambda: _gateway_ready(subject, journal_root, journal),
                )
            # _supervise drains ASGI/sync handlers without a forced cancel timeout.
            # _owned shields construction, recovery AND this entire resource scope.

    with _stop_event(stopping) as stop:
        await _owned(body(stop), stop)


def main(argv: Sequence[str] | None = None) -> int:
    os.umask(0o077)
    for key in tuple(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args[:1] == ["gateway"]:
            _require(len(args) == 2 or (len(args) == 3 and args[2] == "--initialize"))
            _require(bool(_SUBJECT.fullmatch(args[1])))
            asyncio.run(_controlled_gateway(args[1], initialize=len(args) == 3))
        else:
            from provision_accounts import Lane, Plan, read_document

            if len(args) == 2 and args[0] == "host":
                args = args[1:]
            _require(len(args) == 1)
            root = _absolute(args[0])
            require_private_settings_root(root)
            plan = Plan.model_validate(read_document(root / "plan.json"))
            _require(root.name == plan.subject)
            doc = read_document(root / "storage-socket.json")
            spec = None if doc is None else SocketSpec.from_document(doc, root)
            asyncio.run(serve(Lane(plan, root), storage_socket=spec))
        return 0
    except Exception:
        # Never print argv, raw errors, config, URLs, tokens or child output.
        print(_ERROR, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
