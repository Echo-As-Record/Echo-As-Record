"""Provide a protected activation lease and a network sandbox for the device module."""

from __future__ import annotations

import fcntl
import ipaddress
import json
import secrets
import subprocess
from contextlib import contextmanager
from pathlib import Path

from ear_api.device_module import DeviceModule
from ear_api.device_socket import SocketExchange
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
    # Unlike offline account services this instance service explicitly needs IP. Do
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
            "ear_device_exchange.runtime",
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
    activation = control / CONFIG.name
    _save(
        _file(activation),
        dict(
            socket_path=str(SOCKET),
            bearer=token,
            origin=origin,
            directory_file=str(DATA / "identity/accounts.json"),
            exchange_config=str(ROOT / "control/exchange.json"),
        ),
    )
    child = None
    with activation.open("rb") as lease:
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
                    raise RuntimeError("device module failed to drain") from None
