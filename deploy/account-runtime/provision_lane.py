"""Fixed, supervised lane services. Does not dispatch business workers."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

import httpx
import uvicorn
from ear_api.interaction_paths import require_private_settings_root
from ear_llm_gateway import Gateway
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.http import create_app as gateway_app
from ear_llm_gateway.journal import Journal
from ear_storage import StorageService
from ear_storage.health import HealthProbe
from ear_storage.http import create_app as storage_app
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayStore, run_relay
from ear_storage_client.remote import RemoteStorageClient
from provision_accounts import Lane, Plan, read_document
from provision_lane_socket import SocketSpec, gateway_listener, socket_http_protocol
from provision_local import relay_config


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # The owner drives shutdown of both listeners and relay, together.


def _listen(port: int) -> socket.socket:
    sock = socket.socket()
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        return sock
    except BaseException:
        sock.close()
        raise


async def serve(lane: Lane, *, storage_socket: SocketSpec | None = None) -> None:
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopping.set)
    root = lane.root
    services = read_document(root / "services.json")
    publisher = read_document(root / "identities" / "recording.json")
    writer = read_document(root / "identities" / "llm_gateway.json")
    if services is None or publisher is None or writer is None:
        raise ValueError("unprepared lane services")
    dsn = services["dsn"]
    broker = relay_config(lane)
    with ExitStack() as stack:
        storage_listeners: list[socket.socket] = []
        peers: dict[str, int] = {}
        gateway_uds: str | None = None
        if storage_socket is not None:
            unix = stack.enter_context(storage_socket.listen(lane.plan.subject))
            storage_listeners.append(unix.sock)
            peers[unix.address] = unix.peer_uid
        if storage_socket is None or storage_socket.storage_loopback:
            storage_listeners.append(stack.enter_context(_listen(lane.plan.storage_port)))
        else:
            local = stack.enter_context(gateway_listener(root))
            storage_listeners.append(local.sock)
            peers[local.address] = local.peer_uid
            gateway_uds = local.inode_address
        gateway_socket = stack.enter_context(_listen(lane.plan.gateway_port))
        service = StorageService(
            dsn,
            relay_config=broker,
            recording_publish_policy=RecordingPublishPolicy(
                publisher["id"],
                services["recording_profile"],
            ),
        )

        def storage_client(token: str, *, timeout: float = 35) -> RemoteStorageClient:
            return RemoteStorageClient(
                token,
                lane.plan.storage_url,
                timeout=timeout,
                transport=(
                    httpx.HTTPTransport(uds=gateway_uds, retries=0, trust_env=False)
                    if gateway_uds is not None
                    else None
                ),
            )

        def server(app, *, unix: bool = False):
            return _Server(
                uvicorn.Config(
                    app,
                    http=socket_http_protocol(peers) if unix else "auto",
                    ws="none" if unix else "auto",
                    log_level="critical",
                    access_log=False,
                    proxy_headers=False,
                    lifespan="off",
                    timeout_graceful_shutdown=8,
                    limit_concurrency=64,
                    backlog=32 if unix else 2048,
                )
            )

        storage_server = server(
            storage_app(service, health_probe=HealthProbe(dsn, broker)), unix=bool(peers)
        )
        servers = [storage_server]
        storage = asyncio.create_task(storage_server.serve(sockets=storage_listeners))
        tasks: list[asyncio.Task[None]] = [storage]

        async def wait_for_stop() -> None:
            await stopping.wait()

        signal_wait = asyncio.create_task(wait_for_stop())
        relay = None
        recovery = None
        try:
            async with asyncio.timeout(4):
                while not storage_server.started:
                    if storage.done() or stopping.is_set():
                        raise RuntimeError("storage listener unavailable")
                    await asyncio.sleep(0.02)
            # The stock Gateway authenticates the writer during construction;
            # the Storage listener must already answer while doing that I/O.
            remote = stack.enter_context(storage_client(writer["token"], timeout=4))
            journal = stack.enter_context(
                closing(Journal(str(root / "gateway" / "journal.sqlite3")))
            )
            gateway = await asyncio.to_thread(
                Gateway,
                callers=storage_client,
                writer=remote,
                provider=AccountProfileProvider(
                    profile_file=lane.profile_file,
                    approved_base_urls=tuple(services["approved_base_urls"]),
                ),
                journal=journal,
                aliases={"default": "default"},
            )

            async def recover() -> None:
                # Match the stock CLI: drain processed (including quarantined)
                # batches before listening. Keep Storage's event loop responsive.
                while not stopping.is_set():
                    batch = await asyncio.to_thread(gateway.recover_batch, limit=100)
                    if not batch.processed:
                        return

            recovery = asyncio.create_task(recover())
            done, _ = await asyncio.wait(
                [recovery, storage, signal_wait], return_when=asyncio.FIRST_COMPLETED
            )
            if stopping.is_set():
                return
            if storage in done:
                raise RuntimeError("storage listener unavailable")
            await recovery  # Fail closed on audit replay errors; never accept new work.
            gateway_server = server(gateway_app(gateway))
            servers.append(gateway_server)
            tasks.append(asyncio.create_task(gateway_server.serve(sockets=[gateway_socket])))
            store = RelayStore(dsn, broker)

            async def pump_relay() -> None:
                await run_relay(store)

            relay = asyncio.create_task(pump_relay())
            done, _ = await asyncio.wait(
                [*tasks, relay, signal_wait], return_when=asyncio.FIRST_COMPLETED
            )
            if signal_wait not in done:
                raise RuntimeError("lane service stopped")
        finally:
            stopping.set()
            if recovery is not None:
                # Cancelling to_thread would abandon a live writer. Finish its
                # current batch before stopping Storage or closing the journal.
                await asyncio.gather(recovery, return_exceptions=True)
            for instance in servers:
                instance.should_exit = True
            if relay is not None:
                relay.cancel()
            signal_wait.cancel()
            shutdown = [*tasks, signal_wait]
            if relay is not None:
                shutdown.append(relay)
            await asyncio.gather(*shutdown, return_exceptions=True)


def main() -> int:
    os.umask(0o077)
    for key in tuple(os.environ):
        if key.startswith("PG"):
            del os.environ[key]
    try:
        if len(sys.argv) != 2:
            raise ValueError("lane root required")
        root = Path(sys.argv[1])
        require_private_settings_root(root)
        plan = Plan.model_validate(read_document(root / "plan.json"))
        if root.name != plan.subject:
            raise ValueError("wrong lane root")
        # Do not extend the fixed supervisor argv or the API runtime descriptor.
        config = read_document(root / "storage-socket.json")
        spec = None if config is None else SocketSpec.from_document(config, root)
        asyncio.run(serve(Lane(plan, root), storage_socket=spec))
        return 0
    except Exception:
        print("lane service unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
