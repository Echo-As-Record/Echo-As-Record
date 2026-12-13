"""Target-scoped operations on the running, single-owner EarLink event loop.

Only the device sidecar's guarded composition calls these helpers. Registry
ownership is the durable retry manifest: remove rows *last*, never infer a peer
from its name, and never remove the SDK profile, server key or another user's row.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

from ear_device_exchange.registry import ExchangeError

if TYPE_CHECKING:
    from ear_device_exchange.service import DeviceExchange

_ENDPOINT = re.compile(r"[0-9a-f]{64}")
_FILE = re.compile(r"[0-9a-f]{32}")


def _check_staging(root: Path, peer: str) -> tuple[Path, ...]:
    folder = root / peer
    if not os.path.lexists(folder):
        return ()
    if folder.resolve(strict=True) != folder or not folder.is_dir():
        raise ExchangeError("unavailable")
    entries = tuple(folder.iterdir())
    for entry in entries:
        if not _FILE.fullmatch(entry.name) or not entry.is_dir() or entry.is_symlink():
            raise ExchangeError("unavailable")
        for part in entry.iterdir():
            if part.is_symlink() or part.stat().st_dev != root.stat().st_dev:
                raise ExchangeError("unavailable")
            if part.name == "files" and part.is_dir():
                children = list(part.iterdir())
                if len(children) > 1 or any(
                    not p.is_file() or p.is_symlink() or p.stat().st_nlink != 1 for p in children
                ):
                    raise ExchangeError("unavailable")
            elif (
                part.name not in {"metadata.json", "metadata.tmp", "data.part"}
                or not part.is_file()
                or part.stat().st_nlink != 1
            ):
                raise ExchangeError("unavailable")
    return entries


def inspect_peers(exchange: DeviceExchange, account: str) -> tuple[str, ...]:
    reg = exchange._running()
    owned = reg.purge_endpoints(account)
    if not all(isinstance(p, str) and _ENDPOINT.fullmatch(p) for p in owned):
        raise ExchangeError("unavailable")
    # No ownership evidence for a staged/SDK-only peer -> never classify it
    # as absent (or delete it by guessing). Other valid account rows are fine.
    for peer in {p.endpoint_id for p in exchange._server.peers()} | {
        p.name for p in exchange._incoming.iterdir()
    }:
        if not _ENDPOINT.fullmatch(peer) or reg.endpoint(peer, include_revoked=True) is None:
            raise ExchangeError("unavailable")
    for peer in owned:
        _check_staging(exchange._incoming, peer)
    return owned


def device_state_empty(exchange: DeviceExchange, account: str, *, remove: bool) -> bool:
    peers = inspect_peers(exchange, account)
    invites = [k for k, invite in exchange._invites.items() if invite.account == account]
    pairing = exchange._pairing
    pending = pairing is not None and pairing.device.account == account
    if not remove:
        return not (peers or invites or pending)
    for k in invites:
        del exchange._invites[k]
    if pending:
        # The pinned SDK never persists an invite. Its single token must no
        # longer be redeemable; do not clear an invitation for another account.
        exchange._server._invite = None
        exchange._pairing = None
    for peer in peers:
        exchange._server.remove_peer(peer)  # revoke trust and disconnect this session only
    if (
        any(g.peer in peers and (g.receiving or g.committing) for g in exchange._prepared.values())
        or any(p in peers for p in exchange._jobs.values())
        or exchange._revoking.intersection(peers)
    ):
        # Retry after the transfer's finally block, never delete an open file
        # or cancel a possibly committed inbox write and report success.
        raise ExchangeError("busy")
    seen = exchange._server._commands.seen
    for key in tuple(seen):
        if key[0] in peers:
            if not seen[key].reply.done():
                raise ExchangeError("busy")
            del seen[key]
    for peer in peers:
        exchange._cleanup_peer(peer)
        for entry in _check_staging(exchange._incoming, peer):
            exchange._remove_stage(peer, entry.name)
        folder = exchange._incoming / peer
        if folder.is_dir():
            folder.rmdir()
    if {p.endpoint_id for p in exchange._server.peers()}.intersection(peers):
        raise ExchangeError("unavailable")
    exchange._running().purge_endpoints(account, erase=peers)
    return True
