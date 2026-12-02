"""Fixed, supervised loopback service body. Does not dispatch business workers."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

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


async def serve(lane: Lane) -> None:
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
        listeners = [
            stack.enter_context(_listen(p))
            for p in (
                lane.plan.storage_port,
                lane.plan.gateway_port,
            )
        ]
        service = StorageService(
            dsn,
            relay_config=broker,
            recording_publish_policy=RecordingPublishPolicy(
                publisher["id"],
                services["recording_profile"],
            ),
        )

        def server(app):
            return _Server(
                uvicorn.Config(
                    app,
                    log_level="critical",
                    access_log=False,
                    proxy_headers=False,
                    lifespan="off",
                    timeout_graceful_shutdown=8,
                    limit_concurrency=64,
                )
            )

        storage_server = server(storage_app(service, health_probe=HealthProbe(dsn, broker)))
        servers = [storage_server]
        storage = asyncio.create_task(storage_server.serve(sockets=[listeners[0]]))
        tasks: list[asyncio.Task[None]] = [storage]

        async def wait_for_stop() -> None:
            await stopping.wait()

        signal_wait = asyncio.create_task(wait_for_stop())
        relay = None
        try:
            async with asyncio.timeout(4):
                while not storage_server.started:
                    if storage.done() or stopping.is_set():
                        raise RuntimeError("storage listener unavailable")
                    await asyncio.sleep(0.02)
            # The stock Gateway authenticates the writer during construction;
            # the Storage listener must already answer while doing that I/O.
            remote = stack.enter_context(
                RemoteStorageClient(
                    writer["token"],
                    lane.plan.storage_url,
                    timeout=4,
                )
            )
            journal = stack.enter_context(
                closing(Journal(str(root / "gateway" / "journal.sqlite3")))
            )
            gateway = await asyncio.to_thread(
                Gateway,
                callers=lambda token: RemoteStorageClient(token, lane.plan.storage_url),
                writer=remote,
                provider=AccountProfileProvider(
                    profile_file=lane.profile_file,
                    approved_base_urls=tuple(services["approved_base_urls"]),
                ),
                journal=journal,
                aliases={"default": "default"},
            )
            gateway_server = server(gateway_app(gateway))
            servers.append(gateway_server)
            tasks.append(asyncio.create_task(gateway_server.serve(sockets=[listeners[1]])))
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
        asyncio.run(serve(Lane(plan, root)))
        return 0
    except Exception:
        print("lane service unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
