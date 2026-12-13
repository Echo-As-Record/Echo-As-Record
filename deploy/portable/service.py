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


async def serve(publication: RecordingPublishPolicy | None = None) -> None:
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
    service = StorageService(dsn, relay_config=broker, recording_publish_policy=publication)
    store = RelayStore(dsn, broker)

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
        journal = stack.enter_context(closing(_PrivateJournal("/state/journal/journal.sqlite3")))
        remote = stack.enter_context(client(grant["writer"], timeout=4))
        servers: list[_Server] = []
        tasks: list[asyncio.Task] = []

        def start(server: _Server, name: str):
            sock = stack.enter_context(_listener(name))
            servers.append(server)
            tasks.append(asyncio.create_task(server.serve(sockets=[sock])))

        try:
            storage = _server(storage_app(service, health_probe=HealthProbe(dsn, broker)))
            start(storage, "storage.sock")
            async with asyncio.timeout(5):
                while not storage.started:
                    if tasks[0].done() or stop.is_set():
                        raise RuntimeError("storage not running")
                    await asyncio.sleep(0.02)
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
                return
            start(_server(gateway_app(gateway)), "gateway.sock")
            relay = asyncio.create_task(run_relay(store))
            shutdown = asyncio.create_task(stop.wait())
            tasks.extend([relay, shutdown])
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if shutdown not in done:
                raise RuntimeError("service stopped")
        finally:
            for server in servers:
                server.should_exit = True
            for task in tasks[len(servers) :]:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def _run_worker(policy: RecordingPublishPolicy | None) -> None:
    # Both jails deny sendmsg (descriptor passing). CPython 3.12 detects its
    # presence, not whether seccomp permits it, and uses it even for an ordinary
    # write() when backpressure leaves bytes to flush. Select asyncio's own
    # plain-send fallback before creating any transports in this worker process.
    if not hasattr(selector_events, "_HAS_SENDMSG"):
        raise RuntimeError("unsupported asyncio selector transport")
    selector_events._HAS_SENDMSG = False  # pyright: ignore[reportAttributeAccessIssue]
    asyncio.run(serve(policy))


if __name__ == "__main__":
    os.umask(0o077)
    policy = None
    if len(sys.argv) != 1:
        if len(sys.argv) != 4 or sys.argv[1] != "--publication":
            raise SystemExit(2)
        policy = RecordingPublishPolicy(sys.argv[2], sys.argv[3], task_placement=True)
    _run_worker(policy)
