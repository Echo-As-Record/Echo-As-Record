"""POSIX EarLink PC receiver and private local administration socket."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import sqlite3
import stat
import sys
import uuid
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any

import segno
from ear_adapter.recording_intake import IntakeStorageError
from earlink import EarLinkServer, PairingRequest  # pyright: ignore[reportMissingImports]
from earlink.transfer import FileInfo, Inbox  # pyright: ignore[reportMissingImports]
from earlink.wire import DEFAULT_RELAY_QUIC_PORT, ENDPOINT_ID, ProtocolError, valid  # pyright: ignore[reportMissingImports]

from ear_ingest.earlink_imports import (
    MAX_AUDIO_BYTES,
    MAX_CONTEXT_BYTES,
    Device,
    ImportRejected,
    Imports,
    _sync_directory,
    recording_request,
)
from ear_ingest.native import NativeConflict, utc_datetime
from ear_ingest.record import component

DEFAULT_RELAY = "https://relay.mythlink.cn:30000"


def private(path: Path, *, directory: bool) -> None:
    info = path.stat()
    if (
        path.resolve() != path
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise ValueError("Expected an owned private directory (0700) or file (0600)")


def devices(path: Path) -> dict[str, Device]:
    private(path, directory=False)
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError("Endpoint mappings must be an object")
    result = {}
    roots: dict[str, Path] = {}
    seen = set()
    for peer, value in raw.items():
        if (
            not valid(ENDPOINT_ID, peer)
            or not isinstance(value, dict)
            or set(value) != {"account", "device", "root", "after"}
        ):
            raise ValueError("Invalid endpoint mapping")
        if any(not isinstance(value[key], str) for key in value):
            raise ValueError("Endpoint mapping fields must be strings")
        account = component(value["account"])
        device = component(value["device"]).lower()
        root = Path(value["root"])
        after = utc_datetime(value["after"])
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("Native queue must be an absolute physical path")
        if (
            (account in roots and roots[account] != root)
            or any(
                other != account
                and (root == existing or root in existing.parents or existing in root.parents)
                for other, existing in roots.items()
            )
            or (account, device) in seen
        ):
            raise ValueError("Accounts require separate queues and unique device bindings")
        roots[account] = root
        seen.add((account, device))
        result[peer] = Device(account, device, root, after)
    return result


class Files(Inbox):
    """Reject unregistered identities and oversized files before the SDK creates paths."""

    def __init__(self, endpoint: Endpoint):
        super().__init__(endpoint.root / "received")
        self.endpoint = endpoint

    async def _receive(self, peer_id: str, info: FileInfo, sender, receiver):
        if not self.endpoint.allowed(peer_id):
            raise ProtocolError("device_removed")
        limit = (
            MAX_AUDIO_BYTES
            if info.name.lower().endswith(".m4a")
            else MAX_CONTEXT_BYTES
            if info.name.lower().endswith(".jsonl.gz")
            else 0
        )
        if not 18 <= info.size <= limit:
            raise ProtocolError("invalid_recording")
        return await super()._receive(peer_id, info, sender, receiver)


class Endpoint:
    def __init__(
        self,
        root: Path,
        mappings: dict[str, Device],
        *,
        name: str = "EAR Server",
        relay: str = DEFAULT_RELAY,
        port: int = DEFAULT_RELAY_QUIC_PORT,
        bind: str | None = None,
    ):
        if "Server" not in name:
            raise ValueError("Invitation name must contain Server")
        self.root, self.mappings = root, mappings
        self.server = EarLinkServer(
            state_dir=root,
            name=name,
            relay_url=relay,
            relay_quic_port=port,
            bind_addr=bind,
            allow_file_key=True,
            approve_pairing=self.approve,
        )
        # Pinned SDK has no public inbox policy hook; same extension point as EAR-Desktop.
        self.server._inbox = Files(self)
        self.server.register_handler("recording.import", self.receive)
        self.imports = Imports(root)
        self.pending: dict[str, tuple[PairingRequest, asyncio.Future[bool]]] = {}
        self.running: dict[str, tuple[dict, asyncio.Task[dict]]] = {}
        self.revoked: set[str] = set()
        self.closing = False

    def allowed(self, peer: str) -> bool:
        return (
            not self.closing
            and peer in self.mappings
            and peer not in self.revoked
            and any(p.endpoint_id == peer for p in self.server.peers())
        )

    async def approve(self, request: PairingRequest) -> bool:
        if request.endpoint_id not in self.mappings:
            return False
        identifier = uuid.uuid4().hex
        answer = asyncio.get_running_loop().create_future()
        self.pending[identifier] = (request, answer)
        try:
            async with asyncio.timeout(request.expires_in):
                approved = await answer
            return approved and request.endpoint_id not in self.revoked
        except TimeoutError:
            return False
        finally:
            self.pending.pop(identifier, None)

    async def receive(self, peer: str, args: dict) -> dict:
        identifier = args.get("id") if isinstance(args, dict) else None
        failure = {"id": identifier, "imported": False}
        if not self.allowed(peer):
            return {**failure, "error": "device_removed"}
        try:
            request = recording_request(args)
        except ImportRejected as exc:
            return {**failure, "error": str(exc)}
        running = self.running.get(peer)
        if running is not None:
            if running[0] != request:
                return {**failure, "error": "busy"}
            return await asyncio.shield(running[1])
        if len(self.running) >= 4:
            return {**failure, "error": "busy"}
        task = asyncio.create_task(self.import_recording(peer, request))
        self.running[peer] = (request, task)
        return await asyncio.shield(task)

    async def import_recording(self, peer: str, request: dict) -> dict:
        failure = {"id": request["id"], "imported": False}
        try:
            await asyncio.to_thread(self.imports.accept, peer, self.mappings[peer], request)
            if not self.allowed(peer):
                raise ImportRejected("device_removed")
            return {"id": request["id"], "imported": True}
        except ImportRejected as exc:
            return {**failure, "error": str(exc)}
        except NativeConflict:
            return {**failure, "error": "conflict"}
        except (OSError, sqlite3.Error, IntakeStorageError):
            return {**failure, "error": "storage_error"}
        except ValueError:
            return {**failure, "error": "invalid_recording"}
        except Exception:
            return {**failure, "error": "storage_error"}
        finally:
            self.running.pop(peer, None)

    async def relay_status(self) -> str:
        # Observe the existing SDK instance; never start another identity or request approval.
        try:
            async with asyncio.timeout(3):
                await self.server._running_endpoint().online()
            return "online"
        except TimeoutError:
            return "not_online"

    async def command(self, method: str, argument: str | None = None) -> Any:
        if method == "invite":
            return {"text": self.server.create_invite()}
        if method == "peers":
            return [asdict(peer) for peer in self.server.peers()]
        if method == "status":
            return {
                "endpoint_id": self.server.endpoint_id,
                "relay": await self.relay_status(),
                "peers": await self.command("peers"),
                "imports": await asyncio.to_thread(self.imports.recent),
                "importing": len(self.running),
            }
        if method == "pairing.list":
            return [
                {"request": key, "endpoint_id": req.endpoint_id, "name": req.name}
                for key, (req, _) in self.pending.items()
            ]
        if method in {"pairing.approve", "pairing.reject"}:
            pending = self.pending.get(argument or "")
            if pending is None or pending[1].done():
                raise ValueError("Pairing request expired")
            if method == "pairing.approve":
                self.revoked.discard(pending[0].endpoint_id)
            pending[1].set_result(method == "pairing.approve")
            return {"decision_recorded": True}
        if method == "remove":
            if not valid(ENDPOINT_ID, argument):
                raise ValueError("Invalid endpoint")
            assert argument is not None
            self.revoked.add(argument)
            for request, answer in self.pending.values():
                if request.endpoint_id == argument and not answer.done():
                    answer.set_result(False)
            # Fence new operations immediately, then drain already admitted durable writes.
            # Do not release the profile while a worker thread owns a commit.
            running = self.running.get(argument)
            if running is not None:
                await asyncio.shield(running[1])
            return {"removed": self.server.remove_peer(argument)}
        raise ValueError("Unsupported command")

    async def control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(300):
                request = json.loads(await reader.readline())
                result = await self.command(request["method"], request.get("argument"))
                writer.write(json.dumps({"result": result}).encode() + b"\n")
                await writer.drain()
        except Exception:
            writer.write(b'{"error":"Invalid command or unavailable local state"}\n')
            with suppress(Exception):
                await writer.drain()
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()

    async def run(self) -> None:
        socket = self.root / "control.sock"
        if len(os.fsencode(socket)) > 100:
            raise ValueError("State path is too long for a portable Unix socket")
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stopped.set)
        try:
            key = self.root / "device.key"
            if key.exists() or key.is_symlink():
                private(key, directory=False)
            await self.server.start()
            private(self.root / "device.key", directory=False)
            _sync_directory(self.root)
            _sync_directory(self.root.parent)
            socket.unlink(missing_ok=True)
            async with await asyncio.start_unix_server(self.control, path=socket, limit=65536):
                os.chmod(socket, 0o600)
                print(
                    json.dumps({"ready": True, "endpoint_id": self.server.endpoint_id}), flush=True
                )
                await stopped.wait()
        finally:
            self.closing = True
            for _, answer in self.pending.values():
                if not answer.done():
                    answer.set_result(False)
            await asyncio.gather(
                *(task for _, task in tuple(self.running.values())), return_exceptions=True
            )
            await self.server.close()
            socket.unlink(missing_ok=True)
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)


async def control(root: Path, method: str, argument: str | None) -> Any:
    reader, writer = await asyncio.open_unix_connection(root / "control.sock")
    try:
        writer.write(json.dumps({"method": method, "argument": argument}).encode() + b"\n")
        await writer.drain()
        async with asyncio.timeout(305):
            response = json.loads(await reader.readline())
        if "error" in response:
            raise ValueError(response["error"])
        return response["result"]
    finally:
        writer.close()
        await writer.wait_closed()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--devices", type=Path, required=True)
    serve.add_argument("--name", default="EAR Server")
    serve.add_argument("--relay", default=DEFAULT_RELAY)
    serve.add_argument("--relay-quic-port", type=int, default=DEFAULT_RELAY_QUIC_PORT)
    serve.add_argument("--bind")
    for name in ("status", "peers", "invite"):
        sub.add_parser(name)
    sub.add_parser("remove").add_argument("argument")
    pairing = sub.add_parser("pairing").add_subparsers(dest="decision", required=True)
    pairing.add_parser("list")
    for name in ("approve", "reject"):
        pairing.add_parser(name).add_argument("argument")
    args = parser.parse_args()
    try:
        if os.name != "posix":
            raise ValueError("EarLink server requires POSIX")
        os.umask(0o077)
        root = args.state_dir.expanduser().absolute()
        if args.command == "serve":
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        private(root, directory=True)
        if args.command == "serve":
            fd = os.open(root / "service.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                endpoint = Endpoint(
                    root,
                    devices(args.devices.absolute()),
                    name=args.name,
                    relay=args.relay,
                    port=args.relay_quic_port,
                    bind=args.bind,
                )
                asyncio.run(endpoint.run())
            finally:
                os.close(fd)
        else:
            method = "pairing." + args.decision if args.command == "pairing" else args.command
            result = asyncio.run(control(root, method, getattr(args, "argument", None)))
            if args.command == "invite":
                print(result["text"])
                segno.make(result["text"]).terminal(compact=True)
            else:
                print(json.dumps(result, ensure_ascii=False))
        return 0
    except (OSError, RuntimeError, ValueError):
        print(
            "EarLink operation failed; check private configuration and running profile",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
