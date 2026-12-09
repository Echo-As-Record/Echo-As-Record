"""Device host for the native sandbox and the Compose sidecar.

Only the core writes control/. A locked worker.json inode is one activation;
replacing it rotates the RPC bearer and forces a restart even for identical intent.
"""

from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import json
import os
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from ear_api.device_module import DeviceModule, _record
from ear_api.device_socket import SocketExchange, SocketExchangeError
from ear_api.directory_primitives import GatewayError
from ear_api.interaction_paths import require_private_settings_root
from ear_api.private_settings import PrivateSettingsFile

DATA = Path("/state/data")
ROOT = DATA / "devices"
CONFIG = ROOT / "control/worker.json"
SOCKET = ROOT / "rpc/device.sock"


def validate_bind(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid device bind")
    address, _, port = value.rpartition(":")
    if not port.isascii() or not port.isdecimal() or len(port) > 5 or int(port) > 65535:
        raise ValueError("invalid device port")
    if address.startswith("[") and address.endswith("]") and "%" not in address:
        literal = f"[{ipaddress.IPv6Address(address[1:-1])}]"
    else:
        literal = str(ipaddress.IPv4Address(address))
    if value != f"{literal}:{int(port)}":
        raise ValueError("invalid device bind")
    return value


def _save(file: PrivateSettingsFile, obj: dict) -> None:
    with file.locked(write=True) as fd:
        file.read(fd)  # refuse symlinks, foreign files and unsafe modes before replacing
        file.write(fd, json.dumps(obj).encode())


def _file(path: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(path, 4096, "device_module_unavailable")


def _native(bundle: Path, data: Path):
    # Unlike per-account workers this instance service explicitly needs IP. Do
    # not give it the host filesystem, core data, a host PID view or control writes.
    root = bundle / "rootfs"
    args = [
        str(bundle / "bwrap"),
        "--unshare-user",
        "--disable-userns",
        "--assert-userns-disabled",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-cgroup",
        "--cap-drop",
        "ALL",
        "--new-session",
        "--die-with-parent",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--setenv",
        "SSL_CERT_FILE",
        "/python/lib/python3.12/site-packages/certifi/cacert.pem",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--size",
        "16777216",
        "--tmpfs",
        "/tmp",
    ]
    for lib in ("lib", "lib64", "usr", "python"):
        if (root / lib).is_dir():
            args.extend(["--ro-bind", str(root / lib), "/" + lib])
    args.extend(
        ["--ro-bind", str(bundle / "device-packages"), "/python/lib/python3.12/site-packages"]
    )
    for name in ("hosts", "resolv.conf"):
        args.extend(["--ro-bind-try", "/etc/" + name, "/etc/" + name])
    for name in (
        "identity",
        "devices/control",
        "devices/rpc",
        "devices/state",
        "devices/materials",
    ):
        mode = "--ro-bind" if name in ("identity", "devices/control") else "--bind"
        args.extend([mode, str(data / name), str(DATA / name)])
    args.extend(
        [
            "--remount-ro",
            "/",
            "--",
            "/python/bin/python3.12",
            "-IBm",
            "portable.devices",
            str(DATA),
            "--native",
        ]
    )
    return subprocess.Popen(
        args,
        env={},
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        umask=0o077,
    )


@contextmanager
def attach(bundle: Path, data: Path, origin: str, *, compose: bool, bind: str):
    root = data / "devices"
    for path in (root, *(root / n for n in ("control", "rpc", "state", "materials"))):
        path.mkdir(mode=0o700, exist_ok=True)
        require_private_settings_root(path)
    control = root / "control"
    admin = DeviceModule(str(control), receipt_directory=root / "rpc")
    token = secrets.token_urlsafe(32)
    client = SocketExchange(root / "rpc/device.sock", bearer=token)
    _save(
        _file(control / "exchange.json"),
        dict(
            state_dir=str(ROOT / "state"),
            materials_root=str(ROOT / "materials"),
            audio_target="speech",
            bind=validate_bind(bind),
        ),
    )
    worker = control / CONFIG.name
    _save(
        _file(worker),
        dict(
            socket_path=str(SOCKET),
            bearer=token,
            origin=origin,
            directory_file=str(DATA / "identity/accounts.json"),
            exchange_config=str(ROOT / "control/exchange.json"),
        ),
    )
    child = None
    with worker.open("rb") as lease:
        # Probes only take a transient shared lock on this freshly replaced inode.
        fcntl.flock(lease, fcntl.LOCK_EX)
        if not compose:
            child = _native(bundle, data)
        try:
            yield dict(device_exchange=client, portable_controller=admin)
        finally:
            fcntl.flock(lease, fcntl.LOCK_UN)
            if child is not None:
                try:
                    child.wait(timeout=18)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                    raise RuntimeError("device supervisor failed to drain") from None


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


async def _ready() -> bool:
    config = _file(CONFIG)
    with config.locked(write=False) as fd:
        row = json.loads(config.read(fd) or b"{}")
    client = SocketExchange(SOCKET, bearer=row["bearer"], timeout=1)
    await client.start()
    try:
        await client.require_ready()
    except SocketExchangeError:
        return False
    finally:
        await client.close()
    return True


def _stop(child):
    if child is not None and child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def supervise(stop: threading.Event, *, native: bool):
    admin = DeviceModule(str(ROOT / "control"), receipt_directory=ROOT / "rpc")
    child = active = acknowledged = None
    retry = 0.0
    try:
        while not stop.is_set():
            try:
                lease = _activation(CONFIG)
                if not lease and native:
                    return
                with admin.intent.locked(write=False) as fd:
                    intent = _record(admin.intent.read(fd)) or {"revision": 0, "enabled": False}
                key = (lease, intent["revision"])
                if active != key or (child is not None and child.poll() is not None):
                    _stop(child)
                    retry = time.monotonic() + 3 if active == key else 0.0
                    child = acknowledged = None
                    active = key
                if lease and intent["enabled"] and child is None and time.monotonic() >= retry:
                    child = subprocess.Popen(
                        [sys.executable, "-IBm", "ear_device_exchange.worker", str(CONFIG)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        umask=0o077,
                    )
                if (
                    lease
                    and acknowledged != key
                    and (not intent["enabled"] or (child is not None and asyncio.run(_ready())))
                    and _activation(CONFIG) == lease
                ):
                    _save(admin.receipt, intent)
                    acknowledged = key
            except (OSError, GatewayError, ValueError, KeyError):
                # Invalid/unreadable intent never permits continued network access.
                _stop(child)
                child = active = acknowledged = None
            stop.wait(0.3)
    finally:
        _stop(child)


if __name__ == "__main__":
    if sys.argv[1:] not in ([str(DATA)], [str(DATA), "--native"]):
        sys.exit("invalid device manager arguments")
    os.umask(0o077)
    shutdown = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: shutdown.set())
    supervise(shutdown, native=sys.argv[1:] == [str(DATA), "--native"])
