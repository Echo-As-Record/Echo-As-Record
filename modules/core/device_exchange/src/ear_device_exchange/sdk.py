"""Only optional EarLink import boundary; adapt the pinned SDK's inbox hook."""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ear_materials import MaterialRejected, MaterialUnavailable

from ear_device_exchange.registry import ExchangeError

if TYPE_CHECKING:
    from ear_device_exchange.service import DeviceExchange


def listener_running(server: Any) -> bool:
    # The pinned SDK exposes endpoint_id only for a bound endpoint, but no
    # public liveness accessor for its accept loop. Never report a dead loop as OK.
    try:
        return bool(server.endpoint_id and server._listener and not server._listener.done())
    except (AttributeError, RuntimeError):
        return False


def _verified_partial(error: OSError, directory: Path, name: str, size: int) -> Path:
    # In the pinned SDK only this rename follows EOF, SHA-256 verification and fsync.
    # Landlock ABI 1 denies even same-filesystem moves across directories. Keep the
    # verified bytes in place for this grant only; submit rechecks the digest.
    partial = directory / "data.part"
    final = directory / "files" / name
    if (
        error.errno != errno.EXDEV
        or error.filename != str(partial)
        or error.filename2 != str(final)
        or partial.resolve() != partial
        or final.resolve() != final
        or os.path.lexists(final)
    ):
        raise error
    info = partial.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_size != size
        or info.st_dev != final.parent.stat().st_dev
    ):
        raise error
    return partial


def build_sdk(exchange: DeviceExchange, profile: Path) -> Any:
    from earlink import EarLinkServer  # pyright: ignore[reportMissingImports]
    from earlink.transfer import Inbox  # pyright: ignore[reportMissingImports]
    from earlink.wire import DEFAULT_RELAY_QUIC_PORT, ProtocolError  # pyright: ignore[reportMissingImports]

    class PreparedInbox(Inbox):
        async def _receive(self, peer_id, info, sender, receiver):
            try:
                grant = exchange.file_started(peer_id, info)
            except ExchangeError as exc:
                raise ProtocolError(exc.code) from None
            except MaterialRejected:
                raise ProtocolError("forbidden") from None
            except MaterialUnavailable:
                raise ProtocolError("unavailable") from None
            try:
                async with asyncio.timeout(max(0, grant.deadline - time.monotonic())):
                    try:
                        return await super()._receive(peer_id, info, sender, receiver)
                    except OSError as exc:
                        partial = _verified_partial(
                            exc, self.directory / peer_id / info.id, info.name, info.size
                        )
                        grant.verified_partial = True
                        return partial, True
            finally:
                try:
                    exchange.file_finished(grant)
                except ExchangeError as exc:
                    raise ProtocolError(exc.code) from None

    server = EarLinkServer(
        state_dir=profile,
        name=exchange.name,
        relay_url=exchange.relay_url,
        relay_token=exchange.relay_token,
        relay_quic_port=(
            DEFAULT_RELAY_QUIC_PORT
            if exchange.relay_quic_port is None
            else exchange.relay_quic_port
        ),
        bind_addr=exchange.bind,
        allow_file_key=True,
        approve_pairing=exchange.approve,
    )
    # No public pre-write admission hook in pinned SDK. Keep this use in one file.
    server._inbox = PreparedInbox(exchange.state_dir / "incoming")  # pyright: ignore[reportPrivateUsage]
    server.register_handler("material.prepare", exchange.prepare)
    server.register_handler("material.submit", exchange.submit)
    return server
