"""Ear-facing enrollment and material handlers on the host's asyncio loop."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import os
import re
import secrets
import shutil
import stat
import time
import unicodedata
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlsplit

from ear_contracts.source_material import Material
from ear_materials import (
    Inbox,
    MaterialConflict,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
    Receipt,
    Route,
)
from ear_materials.originals import OriginalRequest, validate_response

from ear_device_exchange.admin import Relay, Settings, check_relay
from ear_device_exchange.registry import (
    Device,
    ExchangeError,
    Registry,
    device_type_for,
    issue_device_id,
    material_source,
    private_directory,
    private_file,
)
from ear_device_exchange.wire import Submission, parse_submission

if TYPE_CHECKING:
    from ear_device_exchange.managed_layout import ManagedLayout

RouteResolver = Callable[[str, str, Material], tuple[Inbox, Route | Policy | None]]
_ENDPOINT = re.compile(r"[0-9a-f]{64}")
_FILE_ID = re.compile(r"[0-9a-f]{32}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_INVITE_TTL = 300
_PAIR_TTL = 120
_PREPARE_TTL = 15 * 60
_MAX_WEB_INVITES = 512
_MAX_PREPARED = 32
_MAX_PREPARED_PER_PEER = 4
_MAX_STAGED_BYTES = 1 << 30


@dataclass(frozen=True, slots=True)
class Invitation:
    account: str
    deadline: float
    device_type: str


@dataclass(frozen=True, slots=True)
class Enrollment:
    device: Device
    deadline: float
    canceled: bool = False


@dataclass(slots=True)
class Preparation:
    peer: str
    submission: Submission
    deadline: float
    receiving: bool = False
    committing: bool = False
    verified_partial: bool = False


class DeviceExchange:
    def __init__(
        self,
        state_dir: Path,
        *,
        origin: str,
        resolve_route: RouteResolver,
        audio_route: Callable[[str], str] | None = None,
        relay_url: str | None = None,
        bind: str | None = None,
        name: str = "Ear",
        relay_quic_port: int | None = None,
        relay_token: str | None = None,
        managed_layout: ManagedLayout | None = None,
        material_root: Callable[[str], Path | None] | None = None,
        admit_account: Callable[[str], AbstractContextManager[None]] | None = None,
    ) -> None:
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or any(c.isspace() or ord(c) < 32 for c in origin)
            or origin.rstrip("/") != f"https://{parsed.netloc}"
        ):
            raise ValueError("device enrollment requires a trusted HTTPS origin")
        _ = parsed.port  # Reject invalid ports during opt-in startup.
        self.managed_layout = managed_layout
        self.state_dir = state_dir
        self.origin = origin.rstrip("/")
        self.resolve_route = resolve_route
        if audio_route is not None and (managed_layout is not None or admit_account is None):
            raise ValueError("audio routing requires an admitted non-purge account")
        self._audio_route = audio_route
        self._material_root = material_root if admit_account is not None else None
        self.admit_account = admit_account or (lambda _account: nullcontext())
        self.relay_url, self.bind, self.name = relay_url, bind, name
        self.relay_quic_port, self.relay_token = relay_quic_port, relay_token
        self._deployment = Relay(relay_url, relay_quic_port if relay_url else None, relay_token)
        self._effective = self._deployment
        self._settings = Settings()
        self._server: Any = None  # Lazy dependency: no SDK import unless opted in.
        self._registry: Registry | None = None
        self._invites: dict[bytes, Invitation] = {}
        self._pairing: Enrollment | None = None  # The pinned SDK has one invite slot.
        self._prepared: dict[tuple[str, str, str], Preparation] = {}
        self._jobs: dict[asyncio.Task[dict[str, Any]], str] = {}
        self._revocations: set[asyncio.Task[None]] = set()
        self._sweeper: asyncio.Task[None] | None = None
        self._closing = False
        self._lock_fd: int | None = None
        self._revoking: set[str] = set()
        self._incoming = state_dir / "incoming"

    async def start(self) -> None:
        if self._server is not None or self._closing:
            raise RuntimeError("device exchange already started or closing")
        from ear_device_exchange.sdk import build_sdk

        private_directory(self.state_dir, create=True)
        lock_path = self.state_dir / "exchange.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            private_file(lock_path)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if self.managed_layout is not None:
                self.managed_layout.before_start()
            await self._start(build_sdk)
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd

    async def _start(self, build_sdk: Callable[[DeviceExchange, Path], Any]) -> None:
        profile = self.state_dir / "sdk"
        private_directory(profile, create=True)
        private_directory(self._incoming, create=True)
        registry = Registry(self.state_dir)
        settings = Settings.load(registry, self._deployment)
        effective = settings.override or self._deployment
        self.relay_url, self.relay_quic_port, self.relay_token = (
            effective.url,
            effective.port,
            effective.token,
        )
        server = build_sdk(self, profile)
        await server.start()
        try:
            # Single SDK profile lock is held. A process restart forgets transport-only
            # grants and staging; persistent receipts remain as the retry authority.
            self._settings, self._effective = settings, effective
            self._registry = registry
            self._server = server
            if self.managed_layout is not None:
                self.managed_layout.started(self)
            for peer in self._incoming.iterdir():
                if _ENDPOINT.fullmatch(peer.name) and not peer.is_symlink() and peer.is_dir():
                    for entry in peer.iterdir():
                        if _FILE_ID.fullmatch(entry.name):
                            self._remove_stage(peer.name, entry.name)
                    with suppress(OSError):
                        peer.rmdir()
            self._sweeper = asyncio.create_task(self._sweep())
        except BaseException:
            self._registry = None
            self._server = None
            await server.close()
            raise

    async def close(self) -> None:
        server = self._server
        if server is None:
            return
        self._closing = True
        try:
            if self._sweeper is not None:
                self._sweeper.cancel()
                await asyncio.gather(self._sweeper, return_exceptions=True)
                self._sweeper = None
            try:
                await server.close()
            finally:
                # A disconnected control stream must not abandon a started transaction.
                await asyncio.gather(
                    *tuple(self._jobs), *tuple(self._revocations), return_exceptions=True
                )
                for key in tuple(self._prepared):
                    self._discard(key)
        finally:
            self._server = None
            self._registry = None
            self._invites.clear()
            self._pairing = None
            self._closing = False
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _running(self) -> Registry:
        if self._closing or self._registry is None:
            raise ExchangeError("unavailable")
        return self._registry

    async def get_admin_settings(self) -> dict:
        self._running()
        desired = self._settings.override or self._deployment
        return {
            "revision": self._settings.revision,
            "origin": self.origin,
            "allow_new_pairing": self._settings.allow_new_pairing,
            "relay": desired.public(),
            "effective_relay": self._effective.public(),
            "restart_required": desired != self._effective,
        }

    async def set_admin_settings(self, body: dict) -> dict:
        # A single SDK host holds exchange.lock. No await between durable CAS and gates.
        self._settings = self._settings.update(body, self._running(), self._deployment)
        if not self._settings.allow_new_pairing:
            self._invites.clear()
            if self._pairing is not None:
                self._pairing = Enrollment(
                    self._pairing.device, self._pairing.deadline, canceled=True
                )
        return await self.get_admin_settings()

    def listener_ready(self) -> bool:
        """Local process readiness. Never probe a relay or return peer/device details."""
        from ear_device_exchange.sdk import listener_running

        return not self._closing and self._registry is not None and listener_running(self._server)

    async def check_admin_settings(self) -> dict:
        self._running()
        from ear_device_exchange.sdk import listener_running

        effective, server = self._effective, self._server
        if not listener_running(server):
            raise ExchangeError("unavailable")
        relay = await check_relay(effective)
        self._running()
        if self._server is not server or not listener_running(server):
            raise ExchangeError("unavailable")
        return {
            "service": "running",
            "origin": self.origin,
            "relay": relay,
            "admission": "unknown" if effective.url else "not_applicable",
            "end_to_end": "not_tested",
        }

    def _expire_invites(self, now: float) -> None:
        self._invites = {key: value for key, value in self._invites.items() if value.deadline > now}
        if self._pairing is not None and self._pairing.deadline <= now:
            self._pairing = None

    async def create_invitation(
        self, account: str, *, device_type: str = "phone"
    ) -> dict[str, str | int]:
        self._running()
        if not self._settings.allow_new_pairing:
            raise ExchangeError("forbidden")
        if (
            not isinstance(account, str)
            or not 1 <= len(account) <= 256
            or not account.isprintable()
            or device_type not in ("phone", "desktop")
        ):
            raise ExchangeError("invalid_request")
        with self.admit_account(account):
            pass
        now = time.monotonic()
        self._expire_invites(now)
        if len(self._invites) >= _MAX_WEB_INVITES:
            raise ExchangeError("busy")
        token = secrets.token_urlsafe(32)
        self._invites[hashlib.sha256(token.encode("ascii")).digest()] = Invitation(
            account, now + _INVITE_TTL, device_type
        )
        link = "ear-device-pair:?" + urlencode({"origin": self.origin, "token": token})
        return {"link": link, "expires_at": int(time.time()) + _INVITE_TTL}

    async def redeem(self, token: str, endpoint_id: str, name: str) -> dict[str, str]:
        registry = self._running()
        if (
            not self._settings.allow_new_pairing
            or not isinstance(token, str)
            or not _TOKEN.fullmatch(token)
        ):
            raise ExchangeError("invalid_invitation")
        if (
            not isinstance(endpoint_id, str)
            or not _ENDPOINT.fullmatch(endpoint_id)
            or not isinstance(name, str)
            or not 1 <= len(name) <= 64
            or not name.strip()
            or any(unicodedata.category(c) in {"Cc", "Cs", "Cf", "Zl", "Zp"} for c in name)
        ):
            raise ExchangeError("invalid_request")
        now = time.monotonic()
        self._expire_invites(now)
        digest = hashlib.sha256(token.encode("ascii")).digest()
        invitation = self._invites.get(digest)
        if invitation is None:
            raise ExchangeError("invalid_invitation")
        if self._pairing is not None or endpoint_id in self._revoking:
            raise ExchangeError("busy")
        account, deadline = invitation.account, invitation.deadline
        with self.admit_account(account):
            pass
        enrolled = registry.endpoint(endpoint_id, include_revoked=True)
        if enrolled is not None:
            # A revoked endpoint keeps its original identity and source for replay.
            if (
                enrolled.account != account
                or device_type_for(enrolled.device_id) != invitation.device_type
            ):
                raise ExchangeError("forbidden")
            device_id = enrolled.device_id
        else:
            device_id = issue_device_id(invitation.device_type)
        ttl = min(float(_PAIR_TTL), deadline - time.monotonic())
        if ttl <= 0:
            raise ExchangeError("invalid_invitation")
        pair_deadline = time.monotonic() + ttl
        try:
            invite = self._server.create_invite(expires_in=ttl)
        except RuntimeError:
            raise ExchangeError("busy") from None
        self._invites.pop(digest)
        self._pairing = Enrollment(
            Device(device_id, endpoint_id, account, name.strip(), int(time.time())), pair_deadline
        )
        return {"invite": invite, "device_id": device_id}

    async def approve(self, request: Any) -> bool:
        pending = self._pairing
        self._pairing = None  # SDK consumes the invite before invoking this callback.
        if (
            not self._settings.allow_new_pairing
            or pending is None
            or pending.canceled
            or pending.deadline <= time.monotonic()
            or request.endpoint_id != pending.device.endpoint_id
        ):
            return False
        try:
            # No yield: registry activation precedes SDK saving its trust and replying.
            with self.admit_account(pending.device.account):
                if pending.deadline <= time.monotonic():
                    return False
                self._running().activate(pending.device)
        except (ExchangeError, MaterialRejected, MaterialUnavailable, OSError):
            return False
        return True

    async def list_devices(self, account: str) -> list[dict[str, str | int]]:
        return [device.view() for device in self._running().devices(account)]

    async def list_materials(self, account: str, before: int | None) -> dict:
        """Return a single metadata page for the authenticated account, never a device RPC."""
        if before is not None and (type(before) is not int or not 1 <= before < 2**63):
            raise ExchangeError("invalid_request")
        registry = self._running()
        resolve = self._material_root
        if resolve is None:
            raise ExchangeError("unavailable")

        def read() -> dict:
            # Hold the same authoritative admission lock as final receipt commit.
            # A write route may create a missing inbox, so never call resolve_route here.
            with self.admit_account(account):
                path = resolve(account)
                if path is None:
                    return {"items": [], "next_before": None}
                page = Inbox.list_metadata(
                    path,
                    sources=registry.material_sources(account),
                    kinds={"recording_audio", "recording_context"},
                    before=before,
                )
                if resolve(account) != path:
                    raise ExchangeError("unavailable")
                return page

        try:
            page = await asyncio.to_thread(read)
        except (MaterialUnavailable, OSError, ValueError, RuntimeError, KeyError, TypeError):
            raise ExchangeError("unavailable") from None
        if self._running() is not registry:
            raise ExchangeError("unavailable")
        return page

    async def originals(self, account: str, request: OriginalRequest) -> dict:
        """Account-only original access; never register this operation with the device SDK."""
        registry = self._running()
        resolve = self._material_root
        if resolve is None:
            raise ExchangeError("unavailable")
        if not isinstance(request, OriginalRequest):
            raise ExchangeError("invalid_request")
        try:
            request = OriginalRequest.model_validate(request.model_dump(), strict=True)
        except ValueError:
            raise ExchangeError("invalid_request") from None

        def access() -> dict:
            # Keep admission through the transaction, including deletes. Never allocate a
            # route here, or let the caller's optional filter confer source ownership.
            with self.admit_account(account):
                path = resolve(account)
                if path is None:
                    if request.op == "list":
                        return {"items": [], "next_before": None}
                    raise ExchangeError("not_found")
                private_directory(path)
                inbox = Inbox.open_existing(path)
                sources = registry.material_sources(account)
                if resolve(account) != path or self._running() is not registry:
                    raise ExchangeError("unavailable")
                result = inbox.originals(request, sources=sources)
                if resolve(account) != path:
                    raise ExchangeError("unavailable")
                return validate_response(request, result)

        try:
            result = await asyncio.to_thread(access)
        except ExchangeError:
            raise
        except MaterialConflict:
            raise ExchangeError("conflict") from None
        except MaterialRejected:
            raise ExchangeError("not_found") from None
        except Exception:
            raise ExchangeError("unavailable") from None
        if self._running() is not registry:
            raise ExchangeError("unavailable")
        return result

    async def revoke(self, account: str, device_id: str) -> bool:
        peer = self._running().revoke(account, device_id, int(time.time()))
        if peer is None:
            return False
        if self._pairing is not None and self._pairing.device.endpoint_id == peer:
            # Keep the SDK slot reserved until callback or timeout, but deny its approval.
            self._pairing = Enrollment(self._pairing.device, self._pairing.deadline, canceled=True)
        self._revoking.add(peer)
        task = asyncio.create_task(self._finish_revoke(peer))
        self._revocations.add(task)
        task.add_done_callback(self._revocations.discard)
        await asyncio.shield(task)
        return True

    async def _finish_revoke(self, peer: str) -> None:
        try:
            self._server.remove_peer(peer)
            jobs = tuple(task for task, owner in self._jobs.items() if owner == peer)
            await asyncio.gather(*jobs, return_exceptions=True)
            with suppress(OSError):
                self._cleanup_peer(peer)
        finally:
            self._revoking.discard(peer)

    def _authorized(self, peer: str) -> Device:
        if not isinstance(peer, str) or not _ENDPOINT.fullmatch(peer):
            raise ExchangeError("forbidden")
        device = self._running().endpoint(peer)
        if device is None or not any(p.endpoint_id == peer for p in self._server.peers()):
            raise ExchangeError("forbidden")
        with self.admit_account(device.account):
            return device

    @staticmethod
    def _source(device: Device) -> str:
        return material_source(device.device_id)

    def _resolve(self, device: Device, item: Submission) -> tuple[Inbox, Policy]:
        inbox, route = self.resolve_route(device.account, self._source(device), item.material)
        return inbox, route if isinstance(route, Policy) else Policy([route] if route else [])

    @staticmethod
    def _key(peer: str, item: Submission) -> tuple[str, str, str]:
        return peer, item.material.kind, item.material.material_id

    @staticmethod
    def _receipt(inbox: Inbox, source: str, item: Submission) -> Receipt | None:
        return inbox.receipt(
            source,
            item.material,
            size=item.attachment.size,
            sha256=item.attachment.sha256,
            archive=item.material.kind == "recording_context",
        )

    def _remove_stage(self, peer: str, attachment_id: str) -> None:
        if not _ENDPOINT.fullmatch(peer) or not _FILE_ID.fullmatch(attachment_id):
            raise ValueError("unsafe staged attachment identity")
        path = self._incoming / peer / attachment_id
        if path.resolve() == path and path.is_dir():
            shutil.rmtree(path)
            with suppress(OSError):
                path.parent.rmdir()

    def _discard(self, key: tuple[str, str, str]) -> None:
        grant = self._prepared.get(key)
        if grant is None or grant.receiving or grant.committing:
            return
        self._remove_stage(grant.peer, grant.submission.attachment.id)
        self._prepared.pop(key, None)

    def _cleanup_peer(self, peer: str) -> None:
        for key in tuple(self._prepared):
            if key[0] == peer:
                self._discard(key)

    def _expire_grants(self, now: float) -> None:
        for key, grant in tuple(self._prepared.items()):
            if grant.deadline <= now:
                self._discard(key)

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(30)
            now = time.monotonic()
            self._expire_invites(now)
            with suppress(OSError):
                self._expire_grants(now)

    def file_started(self, peer: str, info: Any) -> Preparation:
        device = self._authorized(peer)
        now = time.monotonic()
        for grant in self._prepared.values():
            attachment = grant.submission.attachment
            if grant.peer != peer or attachment.id != info.id:
                continue
            if grant.deadline <= now or grant.receiving or grant.committing:
                break
            if (info.name, info.size, info.sha256) != (
                attachment.name,
                attachment.size,
                attachment.sha256,
            ):
                raise ExchangeError("conflict")
            _inbox, policy = self._resolve(device, grant.submission)
            limit = policy.limit(
                self._source(device),
                grant.submission.material.kind,
                grant.submission.material.version,
            )
            if attachment.size > limit:
                raise ExchangeError("forbidden")
            grant.verified_partial = False
            grant.receiving = True
            return grant
        raise ExchangeError("not_prepared")

    def file_finished(self, grant: Preparation) -> None:
        grant.receiving = False
        try:
            self._authorized(grant.peer)
        except ExchangeError:
            with suppress(OSError):
                self._discard(self._key(grant.peer, grant.submission))
            raise

    async def prepare(self, peer: str, args: dict) -> dict:
        return await self._handle(peer, args, submit=False)

    async def submit(self, peer: str, args: dict) -> dict:
        return await self._handle(peer, args, submit=True)

    async def _handle(self, peer: str, args: dict, *, submit: bool) -> dict:
        try:
            device = self._authorized(peer)
            item = parse_submission(args)
            source = self._source(device)
            inbox, policy = self._resolve(device, item)
            receipt = await asyncio.to_thread(self._receipt, inbox, source, item)
            if self._authorized(peer) != device:
                raise ExchangeError("forbidden")
            key = self._key(peer, item)
            now = time.monotonic()
            self._expire_grants(now)
            if receipt is not None:
                self._discard(key)
                return (
                    asdict(receipt)
                    if submit
                    else {"upload_required": False, "receipt": asdict(receipt)}
                )
            if item.attachment.size > policy.limit(
                source, item.material.kind, item.material.version
            ):
                raise ExchangeError("forbidden")
            grant = self._prepared.get(key)
            if grant is not None and grant.submission != item:
                raise ExchangeError("conflict")
            if submit:
                if grant is None or grant.deadline <= now:
                    raise ExchangeError("not_prepared")
                if grant.receiving or grant.committing:
                    raise ExchangeError("busy")
                grant.committing = True
                task = asyncio.create_task(self._commit(grant, inbox, device, policy))
                self._jobs[task] = peer
                task.add_done_callback(self._jobs.pop)
                return await asyncio.shield(task)
            if grant is None:
                reservations = tuple(self._prepared.values())
                for other in reservations:
                    if other.peer == peer and other.submission.attachment.id == item.attachment.id:
                        raise ExchangeError("busy")
                if (
                    len(reservations) >= _MAX_PREPARED
                    or sum(other.peer == peer for other in reservations) >= _MAX_PREPARED_PER_PEER
                    or sum(other.submission.attachment.size for other in reservations)
                    + item.attachment.size
                    > _MAX_STAGED_BYTES
                ):
                    raise ExchangeError("busy")
                self._prepared[key] = Preparation(peer, item, now + _PREPARE_TTL)
            elif grant.receiving or grant.committing:
                raise ExchangeError("busy")
            else:
                grant.deadline = now + _PREPARE_TTL
            return {"upload_required": True}
        except ExchangeError as exc:
            return {"error": exc.code}
        except MaterialConflict:
            return {"error": "conflict"}
        except MaterialRejected:
            return {"error": "forbidden"}
        except (MaterialUnavailable, OSError):
            return {"error": "unavailable"}

    def _accept(self, grant: Preparation, inbox: Inbox, device: Device, policy: Policy) -> Receipt:
        item = grant.submission
        attach = item.attachment
        staging = self._incoming / grant.peer / attach.id
        path = staging / "data.part" if grant.verified_partial else staging / "files" / attach.name
        if path.resolve() != path:
            raise ExchangeError("invalid_request")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            raise ExchangeError("missing_attachment") from None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != attach.size or info.st_nlink != 1:
                raise ExchangeError("invalid_request")
            receive = (
                inbox.archive_context
                if item.material.kind == "recording_context"
                else inbox.accept_verified
            )
            with self.admit_account(device.account):
                if self._registry is None or self._registry.endpoint(grant.peer) != device:
                    raise ExchangeError("forbidden")
                if self._audio_route is not None and item.material.kind == "recording_audio":
                    # Only the original, admitted policy authorizes format and size.
                    # Resolve current stages here (never at prepare, replay or delivery).
                    source = self._source(device)
                    limit = policy.limit(source, item.material.kind, item.material.version)
                    if attach.size > limit:
                        raise ExchangeError("forbidden")
                    try:
                        target = self._audio_route(device.account)
                    except Exception:
                        raise ExchangeError("unavailable") from None
                    if target == "originals":
                        return inbox.store_original(
                            source,
                            item.material,
                            stream,
                            size=attach.size,
                            sha256=attach.sha256,
                            max_bytes=limit,
                        )
                    if target not in ("speech", "audio_speech", "audio_ambient", "audio_both"):
                        raise ExchangeError("unavailable")
                    route = policy.route(source, item.material.kind, item.material.version)
                    policy = Policy([route.model_copy(update={"target": target})])
                return receive(
                    self._source(device),
                    item.material,
                    stream,
                    policy,
                    size=attach.size,
                    sha256=attach.sha256,
                )

    async def _commit(
        self, grant: Preparation, inbox: Inbox, device: Device, policy: Policy
    ) -> dict:
        discard = False
        try:
            if self._authorized(grant.peer) != device:
                raise ExchangeError("forbidden")
            receipt = await asyncio.to_thread(self._accept, grant, inbox, device, policy)
            discard = True
            self._authorized(grant.peer)
            return asdict(receipt)
        except ExchangeError as exc:
            discard = discard or exc.code in {"invalid_request", "forbidden"}
            return {"error": exc.code}
        except MaterialConflict:
            discard = True
            return {"error": "conflict"}
        except MaterialRejected:
            discard = True
            return {"error": "invalid_request"}
        except (MaterialUnavailable, OSError):
            return {"error": "unavailable"}
        finally:
            grant.committing = False
            if discard:
                with suppress(OSError):
                    self._discard(self._key(grant.peer, grant.submission))
