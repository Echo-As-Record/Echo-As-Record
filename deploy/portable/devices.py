"""Provide a protected activation lease and a network sandbox for the device module."""

from __future__ import annotations

import fcntl
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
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


def _answer(conn: socket.socket, key: bytes, route: Callable[[str], str]) -> None:
    from .bridge import peer

    if peer(conn)[1] != os.geteuid():
        return
    # One fixed request: nonce (16), NUL-padded canonical subject (32), MAC (32).
    # Separate domains prevent reflecting requests as replies. No bearer on the wire.
    deadline = time.monotonic() + 1
    raw = b""
    while len(raw) < 80:
        conn.settimeout(max(0, deadline - time.monotonic()))
        block = conn.recv(80 - len(raw))
        if not block:
            return
        raw += block
    if not hmac.compare_digest(raw[48:], hmac.digest(key, b"query:" + raw[:48], "sha256")):
        return
    subject = raw[16:48].rstrip(b"\x00").decode("ascii")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject):
        return
    target = route(subject)
    if target not in ("originals", "speech", "audio_speech", "audio_ambient", "audio_both"):
        return
    reply = target.encode("ascii").ljust(16, b"\x00")
    conn.sendall(reply + hmac.digest(key, b"route:" + raw[:48] + reply, "sha256"))


@contextmanager
def _audio_listener(root: Path, token: str, route: Callable[[str], str] | None):
    if route is None:
        yield {}
        return
    from .bridge import listener

    name = "route-" + secrets.token_hex(16) + ".sock"
    stop = threading.Event()
    with listener(root / name) as sock:
        sock.settimeout(0.2)

        def serve():
            while not stop.is_set():
                try:
                    conn, _ = sock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    return
                # No reply means unavailable; never disclose subject or policy errors.
                with conn, suppress(Exception):
                    _answer(conn, token.encode("ascii"), route)

        thread = threading.Thread(target=serve, name="device-audio-route", daemon=True)
        thread.start()
        try:
            yield {"audio_socket": name}
        finally:
            stop.set()
            thread.join(timeout=3)
            if thread.is_alive():
                raise RuntimeError("device route did not drain")


@contextmanager
def attach(
    bundle: Path,
    data: Path,
    origin: str,
    *,
    compose: bool,
    bind: str,
    audio_route: Callable[[str], str] | None = None,
):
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
    with _audio_listener(root / "rpc", token, audio_route) as route_config:
        _save(
            _file(activation),
            dict(
                socket_path=str(SOCKET),
                bearer=token,
                origin=origin,
                directory_file=str(DATA / "identity/accounts.json"),
                exchange_config=str(ROOT / "control/exchange.json"),
                **route_config,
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
