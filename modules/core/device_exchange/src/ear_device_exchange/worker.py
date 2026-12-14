"""Instance-scoped EarLink worker. Its only management listener is a private AF_UNIX socket."""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import hmac
import os
import re
import signal
import socket
import stat
import struct
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import uvicorn
from ear_api import device_never
from ear_api.account_directory import AccountDirectory
from ear_api.cli import _load_config
from ear_api.device_config import configured_sidecar
from ear_api.device_socket import socket_app
from ear_api.directory_primitives import GatewayError
from ear_api.interaction_paths import require_disjoint_settings, require_private_settings_root
from ear_contracts.source_material import KIND, Material
from ear_materials import Inbox, Route
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from ear_device_exchange.managed_layout import ManagedLayout, PurgeRoots, need
from ear_device_exchange.managed_retention import ManagedRetention
from ear_device_exchange.materials import device_inbox
from ear_device_exchange.registry import ExchangeError, private_directory
from ear_device_exchange.service import DeviceExchange


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    socket_path: Path
    bearer: SecretStr
    origin: str
    directory_file: Path
    exchange_config: Path
    audio_socket: Annotated[str, Field(pattern=r"^route-[0-9a-f]{32}\.sock$")] | None = None


class _ManagedRoutes(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    state_dir: Path
    materials_root: Path
    purge_generation: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    purge_roots: PurgeRoots | None = None
    audio_target: Annotated[str, Field(pattern=KIND)]
    bind: str
    relay_url: str | None = None
    relay_token: SecretStr | None = None
    relay_quic_port: Annotated[int, Field(strict=True, ge=1, le=65535)] | None = None

    @model_validator(mode="after")
    def _generation_pair(self):
        if (self.purge_generation is None) != (self.purge_roots is None):
            raise ValueError("incomplete purge generation")
        return self


def _audio_route(settings: WorkerConfig, subject: str, *, jailed: bool = False) -> str:
    """One bounded request to the host holding this activation, without fallback."""
    if settings.audio_socket is None or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject):
        raise ExchangeError("unavailable")
    path = settings.socket_path.with_name(settings.audio_socket)
    key = settings.bearer.get_secret_value().encode("ascii")
    query = os.urandom(16) + subject.encode("ascii").ljust(32, b"\x00")
    try:
        private_directory(path.parent)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            deadline = time.monotonic() + 2
            conn.settimeout(2)
            fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISSOCK(info.st_mode)
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid()
                    or info.st_nlink != 1
                ):
                    raise ExchangeError("unavailable")
                if jailed:
                    # No procfs in the fixed chroot. Pin before/after connect; no
                    # payload leaves until peer verification, and replies require HMAC.
                    conn.connect(str(path))
                    if not os.path.samestat(info, path.lstat()):
                        raise ExchangeError("unavailable")
                else:
                    conn.connect(f"/proc/self/fd/{fd}")
            finally:
                os.close(fd)
            if (
                struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
                != os.geteuid()
            ):
                raise ExchangeError("unavailable")
            conn.sendall(query + hmac.digest(key, b"query:" + query, "sha256"))
            reply = b""
            while len(reply) < 48:
                conn.settimeout(max(0, deadline - time.monotonic()))
                block = conn.recv(48 - len(reply))
                if not block:
                    raise ExchangeError("unavailable")
                reply += block
            if not hmac.compare_digest(
                reply[16:], hmac.digest(key, b"route:" + query + reply[:16], "sha256")
            ):
                raise ExchangeError("unavailable")
            return reply[:16].rstrip(b"\x00").decode("ascii")
    except (OSError, ValueError):
        raise ExchangeError("unavailable") from None


def _managed_exchange(
    settings: WorkerConfig,
    cfg: _ManagedRoutes,
    config_path: Path,
    *,
    jailed: bool = False,
    jail_uid: int = 10001,
) -> DeviceExchange:
    if settings.audio_socket is not None and (
        cfg.purge_generation is not None
        or cfg.audio_target != "speech"
        or config_path != Path("/state/data/devices/control/worker.json")
        or settings.socket_path != Path("/state/data/devices/rpc/device.sock")
    ):
        raise ValueError("audio route requires a portable activation")
    # Also reject physical bind aliases (not just identical strings) and nested mounts.
    roots = [
        cfg.state_dir,
        cfg.materials_root,
        settings.socket_path.parent,
        settings.directory_file.parent,
    ]
    if jailed:
        # Only the root-owned device entry chooses this profile. Its supervisor
        # already excluded nested mounts before chroot; no procfs is exposed.
        base = Path("/state/data/devices")
        if (
            cfg.purge_generation is not None
            or cfg.audio_target != "speech"
            or roots != [base / "state", base / "materials", base / "rpc", base.parent / "identity"]
            or settings.directory_file.name != "accounts.json"
            or config_path != base / "control/worker.json"
            or settings.exchange_config != base / "control/exchange.json"
            or settings.socket_path.name != "device.sock"
            or Path("/proc").exists()
            or os.geteuid() != jail_uid
        ):
            raise ValueError("invalid jailed device layout")
        for root in (*roots, base, base / "control"):
            private_directory(root)
    else:
        for root in roots:
            require_private_settings_root(root)
        require_disjoint_settings((), None, roots, [config_path, settings.exchange_config])
    layout = None
    if cfg.purge_generation is not None and cfg.purge_roots is not None:
        generation = cfg.purge_generation

        def check_config() -> None:
            need(device_never.worker_generation(settings.directory_file.parent, generation))
            for root in roots:
                require_private_settings_root(root)
            require_disjoint_settings((), None, roots, [config_path, settings.exchange_config])
            need(WorkerConfig.model_validate(_load_config(str(config_path))) == settings)
            need(_ManagedRoutes.model_validate(_load_config(str(settings.exchange_config))) == cfg)

        layout = ManagedLayout(
            cfg.state_dir, cfg.materials_root, cfg.purge_roots, cfg.purge_generation, check_config
        )
    directory = AccountDirectory(settings.directory_file)
    inboxes: dict[str, Inbox] = {}

    @contextmanager
    def admit(subject: str) -> Iterator[None]:
        try:
            # No credential/bootstrap/physical alias is accepted as a subject. Re-read the
            # authoritative directory under its shared lock, including over the final write.
            with directory.device_admission(
                subject, prebound=False, device_generation=cfg.purge_generation
            ) as allowed:
                if not allowed:
                    raise ExchangeError("forbidden")
                yield
        except GatewayError as exc:
            raise ExchangeError("forbidden") from exc

    def account_path(subject: str) -> Path:
        return cfg.materials_root / hashlib.sha256(subject.encode("ascii")).hexdigest()

    def material_root(subject: str) -> Path | None:
        if layout is not None:
            return layout.material_root(subject)
        private_directory(cfg.materials_root)
        path = account_path(subject)
        if subject not in inboxes and not os.path.lexists(path):
            return None
        private_directory(path)
        return path

    def route(subject: str, source: str, material: Material) -> tuple[Inbox, Route]:
        if material.version != 1 or material.kind not in ("recording_audio", "recording_context"):
            raise ExchangeError("forbidden")
        with admit(subject):
            if layout is not None:
                inbox = layout.route(subject)
            elif subject not in inboxes:
                # Account names never become path components. Only allocate on first use
                # *after* verifying admission; starting an empty instance needs no account.
                inboxes[subject] = inbox = device_inbox(cfg.materials_root, subject)
            else:
                inbox = inboxes[subject]
        audio = material.kind == "recording_audio"
        return inbox, Route(
            source=source,
            kind=material.kind,
            versions=(1,),
            target=cfg.audio_target if audio else "recording_context_archive",
            max_bytes=(256 if audio else 32) << 20,
        )

    return DeviceExchange(
        cfg.state_dir,
        origin=settings.origin,
        managed_layout=layout,
        admit_account=admit,
        material_root=material_root,
        resolve_route=route,
        audio_route=(lambda subject: _audio_route(settings, subject, jailed=jailed))
        if settings.audio_socket
        else None,
        bind=cfg.bind,
        relay_url=cfg.relay_url,
        relay_quic_port=cfg.relay_quic_port,
        relay_token=cfg.relay_token.get_secret_value() if cfg.relay_token else None,
    )


def _socket_pin(endpoint: Path) -> bytes:
    info = endpoint.lstat()
    if (
        not stat.S_ISSOCK(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
    ):
        raise ValueError("invalid RPC socket")
    return f"{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}\n".encode("ascii")


@contextmanager
def _listener(endpoint: Path) -> Iterator[socket.socket]:
    # Private directory, stable socket name, one instance of this worker per endpoint.
    if not endpoint.is_absolute() or endpoint.parent.resolve(strict=True) != endpoint.parent:
        raise ValueError("physical private socket parent required")
    private_directory(endpoint.parent)
    if endpoint.name in ("", ".", ".."):
        raise ValueError("invalid RPC socket name")
    lock = endpoint.with_name(endpoint.name + ".worker-lock")
    fd = os.open(lock, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR | os.O_CREAT, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise ValueError("unsafe worker lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(endpoint):
            # After a crash only reclaim our recorded socket inode, never an arbitrary
            # stale/foreign socket, symlink, or an endpoint that still accepts RPCs.
            pin = _socket_pin(endpoint)
            if os.pread(fd, 128, 0) != pin:
                raise ValueError("foreign RPC socket")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.5)
                if probe.connect_ex(str(endpoint)) != errno.ECONNREFUSED:
                    raise ValueError("occupied RPC socket")
            if endpoint.resolve(strict=True) != endpoint or _socket_pin(endpoint) != pin:
                raise ValueError("RPC socket changed")
            endpoint.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            previous = os.umask(0o177)
            try:
                listener.bind(str(endpoint))
            finally:
                os.umask(previous)
            pin = _socket_pin(endpoint)
            try:
                os.ftruncate(fd, 0)
                if os.pwrite(fd, pin, 0) != len(pin):
                    raise OSError("short worker lock write")
                os.fsync(fd)
                listener.listen(64)
                yield listener
            finally:
                if (
                    os.path.lexists(endpoint)
                    and endpoint.resolve(strict=True) == endpoint
                    and _socket_pin(endpoint) == pin
                ):
                    endpoint.unlink()
                    os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def run(path: str, *, jailed: bool = False, jail_uid: int = 10001) -> None:
    config_path = Path(path)
    if not config_path.is_absolute() or config_path.resolve(strict=True) != config_path:
        raise ValueError("physical absolute worker config required")
    settings = WorkerConfig.model_validate(_load_config(path))
    exchange_path = settings.exchange_config
    if not exchange_path.is_absolute() or exchange_path.resolve(strict=True) != exchange_path:
        raise ValueError("physical absolute exchange config required")
    raw = _load_config(str(exchange_path))
    retention = None
    if "accounts" in raw:
        if jailed:
            raise ValueError("legacy device config not supported in chroot")
        if settings.audio_socket is not None:
            raise ValueError("legacy activation cannot select audio routes")
        # A statically attested legacy profile keeps its scoped purge handler.
        exchange, retention = configured_sidecar(
            str(exchange_path),
            origin=settings.origin,
            directory=AccountDirectory(settings.directory_file),
        )
    else:
        cfg = _ManagedRoutes.model_validate(raw)
        exchange = _managed_exchange(settings, cfg, config_path, jailed=jailed, jail_uid=jail_uid)
        if exchange.managed_layout is not None:
            # The pinned SDK creates its SQLite DBs via SQLite's default creation mode.
            os.umask(0o077)
            retention = ManagedRetention(
                exchange,
                exchange.managed_layout,
                AccountDirectory(settings.directory_file),
                settings.directory_file.parent,
                cfg.audio_target,
            )
    app = socket_app(
        exchange,
        bearer=settings.bearer,
        listener_ready=exchange.listener_ready,
        retention=retention,
        drain_retention=retention.drain if retention is not None else None,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            ws="none",
            lifespan="on",
            proxy_headers=False,
            access_log=False,
            log_level="warning",
        )
    )

    def stopped(_sig, _frame):
        # Uvicorn re-delivers TERM after its lifespan teardown. Do not let the default
        # handler bypass the Python finally that closes and unlinks our private socket.
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, stopped)
    try:
        with _listener(settings.socket_path) as listener:
            server.run(sockets=[listener])
            if not server.started:
                raise RuntimeError("device worker did not start")
    finally:
        signal.signal(signal.SIGTERM, previous)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", help="Absolute path to protected worker configuration")
    try:
        run(parser.parse_args().config)
    except (OSError, TypeError, RuntimeError, ValueError):
        raise SystemExit("device exchange worker startup failed") from None


if __name__ == "__main__":
    main()
