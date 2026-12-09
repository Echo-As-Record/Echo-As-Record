"""Compose an opt-in device endpoint with protected per-account material routes."""

from __future__ import annotations

import os
import stat
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from ear_contracts.source_material import KIND, Material
from ear_materials.inbox import Inbox
from ear_materials.policy import Route
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ear_api.account_directory import AccountDirectory
from ear_api.cli import _load_config
from ear_api.upstream import GatewayError

if TYPE_CHECKING:
    from ear_device_exchange import DeviceExchange

    from ear_api.device_socket import SocketExchange


class AccountRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    root: Path
    audio_target: Annotated[str, Field(pattern=KIND)]


class DeviceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    state_dir: Path
    bind: str | None = None
    relay_url: str | None = None
    relay_token: SecretStr | None = None
    relay_quic_port: Annotated[int, Field(strict=True, ge=1, le=65535)] | None = None
    accounts: Annotated[dict[str, AccountRoute], Field(min_length=1)]


def _private_root(path: Path) -> Path:
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("device exchange requires physical absolute state directories")
    info = path.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700 or not path.is_dir():
        raise ValueError("device exchange requires private state directories")
    return path


class SocketConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    socket_path: Path
    bearer: SecretStr


def configured_socket_exchange(path: str) -> SocketExchange:
    from ear_api import device_never
    from ear_api.device_socket import SocketExchange

    selected = SocketConfig.model_validate(_load_config(path))
    if (
        os.environ.get(device_never.ENV) == device_never.MANAGED
        and selected.socket_path != device_never.SOCKET
    ):
        raise ValueError("unexpected device RPC endpoint")
    return SocketExchange(selected.socket_path, bearer=selected.bearer)


def configured_exchange(
    path: str, *, origin: str, directory: AccountDirectory, prebound: Collection[str]
) -> DeviceExchange:
    return _compose(path, origin=origin, directory=directory, prebound=prebound)[0]


def configured_sidecar(path: str, *, origin: str, directory: AccountDirectory):
    from ear_api.device_retention import DeviceRetention

    exchange, cfg, inboxes = _compose(path, origin=origin, directory=directory, prebound=())

    def check_config():
        from ear_device_exchange import ExchangeError

        if DeviceConfig.model_validate(_load_config(path)) != cfg:
            raise ExchangeError("unavailable")

    return exchange, DeviceRetention(exchange, cfg, directory, inboxes, check_config=check_config)


def _compose(
    path: str, *, origin: str, directory: AccountDirectory, prebound: Collection[str]
) -> tuple[DeviceExchange, DeviceConfig, dict[str, Inbox]]:
    from ear_device_exchange import DeviceExchange, ExchangeError

    cfg = DeviceConfig.model_validate(_load_config(path))
    roots = [
        _private_root(cfg.state_dir),
        *(_private_root(row.root) for row in cfg.accounts.values()),
    ]
    for i, left in enumerate(roots):
        if any(
            left.is_relative_to(right) or right.is_relative_to(left) for right in roots[i + 1 :]
        ):
            raise ValueError("device exchange state and account inboxes must not overlap")
    # Account Inbox objects live for this composition generation, not per upload.
    inboxes = {subject: Inbox(route.root) for subject, route in cfg.accounts.items()}

    @contextmanager
    def admit_account(subject: str) -> Iterator[None]:
        if subject not in inboxes:
            raise ExchangeError("forbidden")
        try:
            with directory.device_admission(subject, prebound=subject in prebound) as allowed:
                if not allowed:
                    raise ExchangeError("forbidden")
                yield
        except GatewayError as exc:
            raise ExchangeError("forbidden") from exc

    def resolve_route(subject: str, source: str, material: Material) -> tuple[Inbox, Route]:
        account = cfg.accounts.get(subject)
        if account is None or material.version != 1:
            raise ExchangeError("forbidden")
        if material.kind == "recording_audio":
            target, limit = account.audio_target, 256 << 20
        elif material.kind == "recording_context":
            target, limit = "recording_context_archive", 32 << 20
        else:
            raise ExchangeError("forbidden")
        return inboxes[subject], Route(
            source=source, kind=material.kind, versions=(1,), target=target, max_bytes=limit
        )

    exchange = DeviceExchange(
        cfg.state_dir,
        origin=origin,
        resolve_route=resolve_route,
        admit_account=admit_account,
        material_root=lambda subject: cfg.accounts[subject].root,
        bind=cfg.bind,
        relay_url=cfg.relay_url,
        relay_token=cfg.relay_token.get_secret_value() if cfg.relay_token else None,
        relay_quic_port=cfg.relay_quic_port,
    )
    return exchange, cfg, inboxes
