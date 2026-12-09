"""Authenticated pending-purge operations for the explicitly provisioned managed generation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from ear_api import device_never
from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError
from ear_materials import MaterialUnavailable
from ear_materials.device_retention import device_materials_empty

from ear_device_exchange.managed_layout import ManagedLayout, identity
from ear_device_exchange.registry import ExchangeError, private_directory
from ear_device_exchange.retention import device_state_empty
from ear_device_exchange.service import DeviceExchange


class ManagedRetention:
    def __init__(
        self,
        exchange: DeviceExchange,
        layout: ManagedLayout,
        directory: AccountDirectory,
        anchor: Path,
        audio_target: str,
    ):
        self.exchange, self.layout, self.directory = exchange, layout, directory
        self.anchor, self.audio_target = anchor, audio_target
        self.busy: dict[str, asyncio.Task[dict]] = {}
        self.closing = False

    async def drain(self) -> None:
        self.closing = True
        await asyncio.gather(*tuple(self.busy.values()), return_exceptions=True)

    async def __call__(
        self,
        *,
        logical: str,
        physical: str,
        revision: int,
        directory_id: list[int],
        action: str,
        proof: str | None = None,
    ) -> dict:
        if self.closing:
            raise ExchangeError("unavailable")
        if logical in self.busy:
            raise ExchangeError("busy")
        if action not in {"capture", "absent", "remove"} or (action == "capture") != (
            proof is None
        ):
            raise ExchangeError("forbidden")

        @contextmanager
        def guard():
            with self.directory.purge_guard(logical, physical, revision) as granted:
                private_directory(self.anchor)
                if (
                    not granted
                    or list(identity(self.anchor)) != directory_id
                    or not device_never.worker_generation(self.anchor, self.layout.generation)
                ):
                    raise ExchangeError("forbidden")
                yield

        def scope():
            core, route, inbox = self.layout.target(logical)
            payload = [
                "managed-device-retention-v1",
                self.layout.generation,
                logical,
                physical,
                directory_id,
                self.layout.pins.model_dump(),
                core,
                route,
                self.audio_target,
            ]
            digest = hashlib.sha256(
                json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
            ).hexdigest()
            if proof is not None and proof != digest:
                raise ExchangeError("forbidden")
            return digest, inbox

        def materials():
            with guard():
                current, inbox = scope()
                empty = inbox is None or device_materials_empty(
                    inbox, self.audio_target, remove=action == "remove"
                )
                return current, empty

        async def run() -> dict:
            with guard():
                current, _ = scope()
                peers_empty = device_state_empty(self.exchange, logical, remove=False)
            observed, empty = await asyncio.to_thread(materials)
            with guard():
                if observed != current or scope()[0] != current:
                    raise ExchangeError("unavailable")
                if action == "capture":
                    return {"proof": current}
                if action == "remove":
                    if not empty or not device_state_empty(self.exchange, logical, remove=True):
                        raise ExchangeError("unavailable")
                    return {"removed": True}
                return {
                    "absent": peers_empty
                    and empty
                    and device_state_empty(self.exchange, logical, remove=False)
                }

        # Disconnected/cancelled requests must not abandon a SQLite transaction or
        # release the profile lock before the final scoped event-loop operation.
        task = asyncio.create_task(run())
        self.busy[logical] = task

        def completed(done: asyncio.Task) -> None:
            self.busy.pop(logical, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(completed)
        try:
            return await asyncio.shield(task)
        except (GatewayError, MaterialUnavailable, OSError, ValueError, sqlite3.Error):
            raise ExchangeError("unavailable") from None
