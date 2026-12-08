"""Sidecar-only deletion handler for the deployed sha256(subject) inbox layout."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

from ear_device_exchange.registry import ExchangeError, private_directory, private_file
from ear_device_exchange.retention import device_state_empty, inspect_peers
from ear_materials.device_retention import device_materials_empty

if TYPE_CHECKING:
    from ear_device_exchange import DeviceExchange
    from ear_materials import Inbox

    from ear_api.account_directory import AccountDirectory
    from ear_api.device_config import DeviceConfig


def _identity(path: Path) -> tuple[int, int]:
    obj = path.stat()
    return obj.st_dev, obj.st_ino


class DeviceRetention:
    def __init__(
        self,
        exchange: DeviceExchange,
        cfg: DeviceConfig,
        directory: AccountDirectory,
        inboxes: dict[str, Inbox],
        *,
        check_config,
    ):
        self.exchange, self.cfg, self.directory, self.inboxes = exchange, cfg, directory, inboxes
        self.check_config = check_config
        self._initial = {
            p: _identity(p)
            for p in (
                cfg.state_dir,
                *(i.root for i in inboxes.values()),
                *(i.root / "materials.sqlite3" for i in inboxes.values()),
            )
        }
        self._busy: dict[str, asyncio.Task[bool]] = {}

    async def drain(self) -> None:
        # Keep the profile lock until all transactions admitted by this instance
        # have exited, even if their HTTP client disconnected.
        await asyncio.gather(*tuple(self._busy.values()), return_exceptions=True)

    def proof(self, logical: str, physical: str) -> str:
        self.check_config()
        base = self.cfg.state_dir.parent
        root = base / "inboxes"
        private_directory(root)
        if self.cfg.state_dir != base / "exchange":
            raise ExchangeError("unavailable")

        def route_path(subject):
            return root / hashlib.sha256(subject.encode()).hexdigest()

        known = {route_path(s) for s in self.cfg.accounts}
        if known != set(root.iterdir()) or any(
            row.root != route_path(s) for s, row in self.cfg.accounts.items()
        ):
            raise ExchangeError("unavailable")
        for path, original in self._initial.items():
            if path.name == "materials.sqlite3":
                private_file(path)
            else:
                private_directory(path)
            if _identity(path) != original:
                raise ExchangeError("unavailable")
        if len(set(self._initial.values())) != len(self._initial):
            raise ExchangeError("unavailable")
        # No nested mounts or bind aliases into another household. /state itself
        # is a bind in the production sidecar namespace; that one is expected.
        for line in Path("/proc/self/mountinfo").read_bytes().splitlines():
            part = line.split()[4]
            for code, byte in (
                (b"\\040", b" "),
                (b"\\011", b"\t"),
                (b"\\012", b"\n"),
                (b"\\134", b"\\"),
            ):
                part = part.replace(code, byte)
            mnt = Path(os.fsdecode(part))
            if mnt != base and mnt.is_relative_to(base):
                raise ExchangeError("unavailable")
        paths = [
            self.directory._file.path.parent,
            base,
            root,
            self.cfg.state_dir,
            self.cfg.state_dir / "devices.sqlite3",
            self.cfg.state_dir / "sdk",
            self.cfg.state_dir / "sdk/trust.sqlite3",
            self.cfg.state_dir / "sdk/device.key",
            self.cfg.state_dir / "incoming",
        ]
        if logical in self.inboxes:
            target = route_path(logical)
            paths.extend((target, target / "materials.sqlite3"))
        # An opaque, stable resource-generation receipt; deliberately excludes
        # mutable peers and revision so interrupted, authorized retries converge.
        payload = ["socket-v1", logical, physical, [(str(p), _identity(p)) for p in paths]]
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()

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
        anchor = self.directory._file.path.parent
        private_directory(anchor)
        if list(_identity(anchor)) != directory_id:
            raise ExchangeError("forbidden")

        def guard():
            return self.directory.purge_guard(logical, physical, revision)

        with guard() as ok:
            if not ok:
                raise ExchangeError("forbidden")
            current = self.proof(logical, physical)
            inspect_peers(self.exchange, logical)
            if action == "capture" and proof is None:
                return {"proof": current}
            if action not in {"absent", "remove"} or proof != current:
                raise ExchangeError("forbidden")
            if logical in self._busy:
                raise ExchangeError("busy")
            remove = action == "remove"
            peers_empty = device_state_empty(self.exchange, logical, remove=remove)

        def materials():
            with guard() as ok:
                if not ok or self.proof(logical, physical) != current:
                    raise ExchangeError("forbidden")
                if logical not in self.inboxes:
                    return True
                return device_materials_empty(
                    self.inboxes[logical], self.cfg.accounts[logical].audio_target, remove=remove
                )

        # A socket timeout/cancellation cannot abandon a thread holding a SQLite
        # transaction. A second request must see busy until the worker has exited.
        task = asyncio.create_task(asyncio.to_thread(materials))
        self._busy[logical] = task

        def completed(done):
            self._busy.pop(logical, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(completed)
        empty = await asyncio.shield(task)
        if remove and not (peers_empty and empty):
            raise ExchangeError("unavailable")
        return {"removed": True} if remove else {"absent": peers_empty and empty}
