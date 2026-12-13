"""Portable device module entry point, run inside the network sandbox only.

The core owns a locked activation and writes administrative intent. The module
owns execution and can only acknowledge observations in its separate RPC root.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from ear_api.device_module import DeviceModule, _record
from ear_api.device_socket import SocketExchange, SocketExchangeError
from ear_api.directory_primitives import GatewayError
from ear_api.private_settings import PrivateSettingsFile

DATA = Path("/state/data")
ROOT = DATA / "devices"
CONFIG = ROOT / "control/worker.json"
SOCKET = ROOT / "rpc/device.sock"


def _activation(path: Path) -> tuple[int, int, int] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
        ):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return info.st_dev, info.st_ino, info.st_ctime_ns
        return None
    finally:
        os.close(fd)


def _intent(admin: DeviceModule, fd: int) -> dict:
    return _record(admin.intent.read(fd)) or {"revision": 0, "enabled": False}


def _acknowledge(admin: DeviceModule, intent: dict, lease: tuple[int, int, int]) -> None:
    # Readiness probing and stopping an old process can both take time. Never
    # acknowledge a superseded revision. Use the same lock order as the API.
    with admin.intent.locked(write=False) as fd, admin.receipt.locked(write=True) as out:
        if _intent(admin, fd) != intent or _activation(CONFIG) != lease:
            raise ValueError("device activation changed")
        admin.receipt.read(out)  # reject unsafe files before replacement
        admin.receipt.write(out, json.dumps(intent).encode("ascii"))


async def _ready() -> bool:
    config = PrivateSettingsFile(CONFIG, 4096, "device_module_unavailable")
    with config.locked(write=False) as fd:
        row = json.loads(config.read(fd) or b"{}")
    if not isinstance(row, dict):
        raise ValueError("invalid device activation")
    client = SocketExchange(SOCKET, bearer=row["bearer"], timeout=1)
    await client.start()
    try:
        await client.require_ready()
    except SocketExchangeError:
        return False
    finally:
        await client.close()
    return True


def _start(
    admin: DeviceModule, intent: dict, lease: tuple[int, int, int], *, jailed: bool = False
) -> subprocess.Popen:
    with admin.intent.locked(write=False) as fd:
        if _intent(admin, fd) != intent or _activation(CONFIG) != lease:
            raise ValueError("device activation changed")
        if jailed:
            # No /dev or procfs in the private root. stdin is the inherited null FD.
            return subprocess.Popen(
                [sys.executable, "-IB", "/device_guard.py", "worker"],
                stdin=0,
                stdout=0,
                stderr=0,
                umask=0o077,
            )
        return subprocess.Popen(
            [sys.executable, "-IBm", "ear_device_exchange.worker", str(CONFIG)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            umask=0o077,
        )


def _stop(child: subprocess.Popen | None) -> None:
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def supervise(stop: threading.Event, *, native: bool, jail_probe=None):
    admin = DeviceModule(str(ROOT / "control"), receipt_directory=ROOT / "rpc")
    child = active = acknowledged = None
    retry = 0.0
    try:
        while not stop.is_set():
            try:
                lease = _activation(CONFIG)
                if lease is None:
                    if native:
                        return
                    _stop(child)
                    child = active = acknowledged = None
                    stop.wait(0.3)
                    continue
                with admin.intent.locked(write=False) as fd:
                    intent = _intent(admin, fd)
                key = (lease, intent["revision"], intent["enabled"])
                if active != key or (child is not None and child.poll() is not None):
                    _stop(child)
                    retry = time.monotonic() + 3 if active == key else 0.0
                    child = acknowledged = None
                    active = key
                if stop.is_set():
                    return
                if intent["enabled"] and child is None and time.monotonic() >= retry:
                    child = (
                        _start(admin, intent, lease, jailed=True)
                        if jail_probe
                        else _start(admin, intent, lease)
                    )
                if acknowledged != key and (
                    not intent["enabled"]
                    or (
                        child is not None
                        and (jail_probe(child.pid) if jail_probe else asyncio.run(_ready()))
                        and child.poll() is None
                    )
                ):
                    _acknowledge(admin, intent, lease)
                    acknowledged = key
            except (OSError, GatewayError, ValueError, KeyError, RecursionError):
                # Invalid/unreadable intent never permits continued network access.
                _stop(child)
                child = active = acknowledged = None
            stop.wait(0.3)
    finally:
        _stop(child)


def main() -> None:
    if sys.argv[1:] not in ([str(DATA)], [str(DATA), "--native"]):
        sys.exit("invalid device manager arguments")
    os.umask(0o077)
    shutdown = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: shutdown.set())
    supervise(shutdown, native=sys.argv[1:] == [str(DATA), "--native"])


if __name__ == "__main__":
    main()
