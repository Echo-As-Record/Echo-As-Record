"""One jailed account. Only the supervisor supplies the immutable grants directory."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import sys
import time
from asyncio import selector_events
from contextlib import ExitStack, closing, contextmanager
from enum import IntEnum
from pathlib import Path

import httpx
import uvicorn
from account_model_policy import lane_provider
from ear_llm_gateway import Gateway
from ear_llm_gateway.http import create_app as gateway_app
from ear_llm_gateway.journal import Journal
from ear_llm_gateway.provider_port import SocketProvider, port_key
from ear_storage import StorageService
from ear_storage.health import HealthProbe
from ear_storage.http import create_app as storage_app
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayConfig, RelayStore, run_relay
from ear_storage_client.remote import RemoteStorageClient
from nats.aio.client import DEFAULT_BUFFER_SIZE, Client, Srv
from nats.aio.transport import TcpTransport
from psycopg.conninfo import make_conninfo
from psycopg.errors import ConnectionTimeout


class _Exit(IntEnum):
    # Only the process exit status crosses the jail boundary. Never encode exception text.
    DATABASE_TIMEOUT = 70
    RELAY_STOPPED = 71
    STORAGE_STOPPED = 72
    GATEWAY_STOPPED = 73
    STORAGE_START = 74
    GATEWAY_START = 75
    WORKER_ERROR = 76


def _database_timeout(task: asyncio.Task) -> bool:
    return not task.cancelled() and isinstance(task.exception(), ConnectionTimeout)


class _Stream(TcpTransport):
    def writelines(self, payload):
        # asyncio.writelines can use sendmsg (also capable of SCM_RIGHTS).
        # Never require descriptor transfer inside the worker sandbox.
        self.write(b"".join(payload))


class _Broker(Client):
    """Use the locked SDK's stream protocol but never dial an advertised address."""

    async def _connect_to_server(self, s: Srv) -> None:
        if s.uri.scheme != "nats" or s.uri.hostname != "127.0.0.1":
            raise ValueError("invalid broker transport")
        s.last_attempt = time.monotonic()
        transport = _Stream()
        async with asyncio.timeout(self.options["connect_timeout"]):
            reader, writer = await asyncio.open_unix_connection(
                "/grants/broker.sock", limit=DEFAULT_BUFFER_SIZE
            )
        transport._bare_io_reader = transport._io_reader = reader
        transport._bare_io_writer = transport._io_writer = writer
        self._transport = transport


class _PrivateJournal(Journal):
    @staticmethod
    def _sqlite_path(directory: int, target: Path) -> str:
        # No procfs inside the jail. One exclusive service owns this private
        # volume. Retain the stock no-follow, inode, sidecar and lock checks.
        if target != Path("/state/journal/journal.sqlite3") or not os.path.samestat(
            os.fstat(directory), target.parent.lstat()
        ):
            raise ValueError("invalid private journal")
        return str(target)


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield  # one lifecycle for both servers and the relay


def _server(app) -> _Server:
    return _Server(
        uvicorn.Config(
            app,
            http="h11",
            ws="none",
            log_level="critical",
            access_log=False,
            proxy_headers=False,
            lifespan="off",
            timeout_graceful_shutdown=8,
            limit_concurrency=64,
            backlog=32,
        )
    )


_PREBOUND = os.environ.get("EAR_PREBOUND")
_LISTENERS = {"control.sock": 4, "storage.sock": 5, "gateway.sock": 6}


@contextmanager
def _listener(name: str):
    path = Path("/state") / name
    descriptor = _LISTENERS[name] if _PREBOUND is not None else None
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM, fileno=descriptor) as sock:
        if descriptor is None:
            sock.bind(str(path))
        elif _PREBOUND not in ("plain", "model") or sock.getsockname() != str(path):
            raise RuntimeError("invalid prebound service socket")
        identity = path.lstat()
        try:
            # The enclosing volume is visible only to this worker and its
            # supervisor. Compose drops DAC_OVERRIDE even for the supervisor.
            path.chmod(0o606)
            yield sock
        finally:
            if os.path.samestat(path.lstat(), identity):
                path.unlink()


async def _serve_http(server: _Server, sock: socket.socket) -> None:
    try:
        await server.serve(sockets=[sock])
    except SystemExit:
        # Uvicorn can call sys.exit during startup. Don't let it abort the event loop.
        raise RuntimeError("HTTP server exited") from None


async def serve(publication: RecordingPublishPolicy | None = None) -> _Exit | None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    grant = json.loads(Path("/grants/lane.json").read_bytes())
    dsn = make_conninfo(
        host="/grants",
        port=5432,
        dbname=grant["database"],
        user=grant["database"] + "_owner",
        password=grant["password"],
        connect_timeout=3,
        sslmode="disable",
    )
    broker = RelayConfig(
        servers=(f"nats://127.0.0.1:{grant['port']}",),
        token=grant["broker"],
        timeout=3,
        max_bytes=48 << 20,
        max_msgs=100_000,
        client_factory=_Broker,
    )
    try:
        service = StorageService(dsn, relay_config=broker, recording_publish_policy=publication)
        store = RelayStore(dsn, broker)
    except ConnectionTimeout:
        return _Exit.DATABASE_TIMEOUT
    except Exception:
        return _Exit.STORAGE_START

    def client(token: str, *, timeout: float = 35) -> RemoteStorageClient:
        return RemoteStorageClient(
            token,
            "http://127.0.0.1:8080",
            timeout=timeout,
            transport=httpx.HTTPTransport(uds="/state/storage.sock", retries=0, trust_env=False),
        )

    async def control(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            if await asyncio.wait_for(reader.readline(), 2) == b"stop\n":
                stop.set()
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            writer.close()

    with ExitStack() as stack:
        control_socket = stack.enter_context(_listener("control.sock"))
        controller = await asyncio.start_unix_server(control, sock=control_socket, limit=32)
        stack.callback(controller.close)
        servers: list[_Server] = []
        tasks: list[asyncio.Task] = []

        def start(server: _Server, name: str) -> asyncio.Task:
            sock = stack.enter_context(_listener(name))
            servers.append(server)
            task = asyncio.create_task(_serve_http(server, sock))
            tasks.append(task)
            return task

        failure = _Exit.GATEWAY_START
        try:
            journal = stack.enter_context(
                closing(_PrivateJournal("/state/journal/journal.sqlite3"))
            )
            remote = stack.enter_context(client(grant["writer"], timeout=4))
            failure = _Exit.STORAGE_START
            storage = _server(storage_app(service, health_probe=HealthProbe(dsn, broker)))
            storage_task = start(storage, "storage.sock")
            async with asyncio.timeout(5):
                while not storage.started and not storage_task.done() and not stop.is_set():
                    await asyncio.sleep(0.02)
            if stop.is_set():
                return None
            if storage_task.done():
                # A server can finish between setting started and the readiness poll.
                if _database_timeout(storage_task):
                    return _Exit.DATABASE_TIMEOUT
                return _Exit.STORAGE_STOPPED if storage.started else _Exit.STORAGE_START
            failure = _Exit.GATEWAY_START
            gateway = await asyncio.to_thread(
                Gateway,
                callers=client,
                writer=remote,
                provider=(
                    SocketProvider(Path("/grants/model.sock"), port_key(grant["password"]))
                    if (
                        _PREBOUND == "model"
                        or (_PREBOUND is None and Path("/grants/model.sock").is_socket())
                    )
                    else lane_provider(
                        Path("/grants/disabled"),
                        {"approved_base_urls": [], "account_models_disabled": True},
                    )
                ),
                attempts=1,
                journal=journal,
                aliases={"default": "default"},
            )
            while not stop.is_set():
                if not (await asyncio.to_thread(gateway.recover_batch, limit=100)).processed:
                    break
            if stop.is_set():
                return None
            gateway_server = _server(gateway_app(gateway))
            start(gateway_server, "gateway.sock")
            failure = _Exit.RELAY_STOPPED
            relay = asyncio.create_task(run_relay(store))
            tasks.append(relay)
            failure = _Exit.WORKER_ERROR
            shutdown = asyncio.create_task(stop.wait())
            tasks.append(shutdown)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if shutdown in done:
                return None
            if any(_database_timeout(task) for task in done):
                return _Exit.DATABASE_TIMEOUT
            if relay in done:
                return _Exit.RELAY_STOPPED
            if storage_task in done:
                return _Exit.STORAGE_STOPPED
            return _Exit.GATEWAY_STOPPED if gateway_server.started else _Exit.GATEWAY_START
        except ConnectionTimeout:
            return _Exit.DATABASE_TIMEOUT
        except Exception:
            return failure
        finally:
            for server in servers:
                server.should_exit = True
            for task in tasks[len(servers) :]:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _run_worker(policy: RecordingPublishPolicy | None) -> _Exit | None:
    # Both jails deny sendmsg (descriptor passing). CPython 3.12 detects its
    # presence, not whether seccomp permits it, and uses it even for an ordinary
    # write() when backpressure leaves bytes to flush. Select asyncio's own
    # plain-send fallback before creating any transports in this worker process.
    if not hasattr(selector_events, "_HAS_SENDMSG"):
        raise RuntimeError("unsupported asyncio selector transport")
    selector_events._HAS_SENDMSG = False  # pyright: ignore[reportAttributeAccessIssue]
    return asyncio.run(serve(policy))


def _main() -> int:
    if len(sys.argv) != 1 and (len(sys.argv) != 4 or sys.argv[1] != "--publication"):
        return 2
    try:
        policy = None
        if len(sys.argv) == 4:
            policy = RecordingPublishPolicy(sys.argv[2], sys.argv[3], task_placement=True)
        return int(_run_worker(policy) or 0)
    except ConnectionTimeout:
        return _Exit.DATABASE_TIMEOUT
    except (Exception, SystemExit):
        return _Exit.WORKER_ERROR


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(_main())
