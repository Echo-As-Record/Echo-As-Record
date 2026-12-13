"""Trusted, one-shot C32 host reconciliation. No caller configuration or fallback lane."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, Self

from ear_api import builtins
from ear_api.account_directory import AccountDirectory
from ear_api.account_model_settings import approved_base
from ear_api.config import Settings
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.models import decode_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_api.runtime_projection import RuntimeLane
from ear_api.upstream import GatewayError
from managed_module_tick import Extensions
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

_LIMIT = 65536
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_CODE = "provision_unavailable"
PendingStatus = Literal["ready", "stopped", "retry", "unknown"]
NatsDockerMode = Literal["system", "rootless-nats-test", "octopus-rootless"]


class UnknownOutcome(RuntimeError):
    """Do not blindly repeat a non-replayable operation or replace existing state."""


class Stopped(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Recording(_Strict):
    adapter_version: str = Field(pattern=r"^ear-native/[0-9]+\.[0-9]+\.[0-9]+\+[a-z0-9-]+$")
    launcher_argv: tuple[str, ...] = Field(min_length=1, max_length=64, repr=False)
    ffmpeg_path: str
    ffprobe_path: str


class _InventoryRoots(_Strict):
    account_directory_file: Path
    managed_runtime_directory: Path
    managed_runtime_resources_directory: Path
    policy_root: Path
    public_origin: str = Field(pattern=r"^http://127\.0\.0\.1:[1-9][0-9]{0,4}$")
    postgres_admin_dsn: SecretStr


class HostInventory(_InventoryRoots):
    nats_image: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    approved_model_base_urls: tuple[str, ...] = Field(max_length=32)
    account_models_disabled: bool = Field(default=False, strict=True)
    recording: Recording
    # Legacy fingerprint input only. Preserve field order, default and encoding for old plans.
    max_lanes: int = Field(default=8, ge=1, le=16, strict=True)
    materials_policy_file: Path | None = None
    nats_docker_mode: NatsDockerMode = "system"
    storage_socket_root: Path | None = None
    api_host_uid: int | None = Field(default=None, strict=True, gt=0, lt=2**32 - 1)

    @field_validator("storage_socket_root", mode="before")
    @classmethod
    def canonical_socket_root(cls, value: object) -> object:
        if value is not None:
            if not isinstance(value, (str, Path)):
                raise ValueError("canonical Storage socket root required")
            path = Path(value)
            if path.anchor != "/" or not path.name or ".." in path.parts or str(path) != str(value):
                raise ValueError("canonical Storage socket root required")
        return value

    @model_serializer(mode="wrap")
    def serialize(self, serialize: SerializerFunctionWrapHandler) -> dict:
        # Preserve the old serialized inventory and fingerprints, including explicit system mode.
        payload = serialize(self)
        if not self.account_models_disabled:
            payload.pop("account_models_disabled", None)
        if self.nats_docker_mode == "system":
            payload.pop("nats_docker_mode", None)
        if self.storage_socket_root is None:
            payload.pop("storage_socket_root", None)
            payload.pop("api_host_uid", None)
        return payload

    @model_validator(mode="after")
    def validate_fixed(self) -> Self:
        if int(self.public_origin.rsplit(":", 1)[1]) > 65535:
            raise ValueError("invalid public origin")
        urls = self.approved_model_base_urls
        if self.account_models_disabled == bool(urls):
            raise ValueError("disabled models require an explicit empty allowlist")
        if tuple(map(approved_base, urls)) != urls or len(set(urls)) != len(urls):
            raise ValueError("invalid model allowlist")
        if (self.storage_socket_root is None) != (self.api_host_uid is None):
            raise ValueError("Storage socket root and API host UID must be configured together")
        if self.api_host_uid == os.geteuid():
            raise ValueError("API host UID must differ from the Storage owner")
        return self

    def lane_model_policy(self) -> dict:
        # Existing lane documents are verified byte-for-byte on resume.
        policy = {"approved_base_urls": list(self.approved_model_base_urls)}
        return policy | ({"account_models_disabled": True} if self.account_models_disabled else {})

    def require_managed_nats(self) -> None:
        if self.nats_docker_mode not in {"system", "octopus-rootless"}:
            raise ValueError("this rootless Docker mode is only for disposable NATS tests")

    def check_paths(self, *, mapped_resource_root: Path | None = None) -> None:
        self.require_managed_nats()
        roots = (
            self.account_directory_file.parent,
            self.managed_runtime_directory,
            self.managed_runtime_resources_directory,
            self.policy_root,
        )
        private = roots
        if mapped_resource_root is not None:
            # Only the control tree is host-owned. Check physical overlap here;
            # the trusted adapter checks ownership and mounts in the API view.
            private = (self.managed_runtime_resources_directory,)
            roots = (*roots, mapped_resource_root)
        for root in private:
            require_private_settings_root(root)
        if not self.account_directory_file.name:
            raise ValueError("invalid account directory file")
        policy = self.materials_policy_file
        if policy is not None:
            require_private_settings_root(policy.parent)
        if self.storage_socket_root is not None:
            from provision_lane_socket import require_socket_root

            assert self.api_host_uid is not None
            require_socket_root(self.storage_socket_root, self.api_host_uid)
            roots = (*roots, self.storage_socket_root)
            if policy is not None:
                # The API socket mount must not expose a materials policy parent either.
                require_disjoint_settings((), None, (self.storage_socket_root, policy.parent), ())
        require_disjoint_settings((), None, roots, (policy,) if policy is not None else ())

    def fingerprint(self) -> str:
        # Omission preserves the fingerprints of existing materials-off plans.
        exclude = {"materials_policy_file"} if self.materials_policy_file is None else None
        payload = self.model_dump_json(exclude=exclude).encode()
        return hashlib.sha256(
            payload + b"\0" + self.postgres_admin_dsn.get_secret_value().encode()
        ).hexdigest()


class PortableInventory(_InventoryRoots):
    """Trusted cold-start input, never accepted by the host CLI or the HTTP API.

    No Docker image, recording launcher or approved model endpoint is invented. The
    caller must have verified the exact instance, cluster and process backend first.
    """

    public_origin: str = Field(pattern=r"^http://127\.0\.0\.1(?::[1-9][0-9]{0,4})?$")
    instance_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    nats_server_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    postgres_socket_root: Path
    boundary: Literal["native-namespace-v1", "compose-uid-v1", "restricted-uid-v1"]
    materials_policy_file: None = None

    @model_validator(mode="after")
    def validate_roots(self) -> Self:
        if (
            self.public_origin != "http://127.0.0.1"
            and int(self.public_origin.rsplit(":", 1)[1]) > 65535
        ):
            raise ValueError("invalid public origin")
        self.check_paths()
        return self

    def check_paths(self) -> None:
        roots = (
            self.account_directory_file.parent,
            self.managed_runtime_directory,
            self.managed_runtime_resources_directory,
            self.policy_root,
            self.postgres_socket_root,
        )
        for path in roots:
            require_private_settings_root(path)
        if self.account_directory_file.name != "accounts.json":
            raise ValueError("expected the portable account directory")
        require_disjoint_settings((), None, roots, ())

    def fingerprint(self) -> str:
        return hashlib.sha256(
            b"portable-cold-v1\0"
            + self.model_dump_json().encode()
            + b"\0"
            # File descriptor numbers are ephemeral. The canonical socket root
            # is part of the inventory and checked against the live pin before use.
            + re.sub(
                r"^host=/proc/self/fd/[0-9]+/run ",
                "host=<pinned> ",
                self.postgres_admin_dsn.get_secret_value(),
            ).encode()
        ).hexdigest()


@dataclass(frozen=True)
class PortableConfig:
    inventory: PortableInventory
    enabled: Literal[True] = field(default=True, init=False)
    standby_database: Literal[False] = field(default=False, init=False)
    fresh_attribution: None = field(default=None, init=False)


class FreshAttribution(_Strict):
    """Explicit operator calibration; absent in old plans and disabled by default."""

    cosine_threshold: float = Field(strict=True, ge=-1, le=1, allow_inf_nan=False)
    gps_threshold_m: float = Field(strict=True, gt=0, allow_inf_nan=False)


class HostConfig(_Strict):
    version: Literal[1] = 1
    enabled: bool = Field(default=False, strict=True)
    inventory: HostInventory | None = None
    # Outside inventory: approved package topology is not an account's identity/fingerprint.
    fresh_attribution: FreshAttribution | None = Field(default=None, exclude_if=lambda v: v is None)
    module_extensions: Extensions | None = Field(default=None, repr=False)
    # Full physical slots are opt-in; lifecycle/claim publication remains in AccountDirectory.
    standby_slot: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
    # Host-only opt-in; never changes the fingerprint of an already published lane.
    standby_database: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)


def _file(path: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(path, _LIMIT, _CODE, trusted_parents=True)


def read_document(path: Path) -> dict | None:
    file = _file(path)
    with file.locked(write=False) as fd:
        raw = file.read(fd)
    return None if raw is None else decode_json_object(raw, max_bytes=_LIMIT)


def _encode(value: dict) -> bytes:
    return (
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def write_fixed(path: Path, data: bytes) -> None:
    file = _file(path)
    with file.locked(write=True) as fd:
        old = file.read(fd)
        if old is None:
            file.write(fd, data)
        elif old != data:
            raise UnknownOutcome("fixed resource differs")
        else:
            # A previous replace may have landed but failed the directory fsync.
            os.fsync(fd)


def write_document(path: Path, value: dict) -> None:
    write_fixed(path, _encode(value))


def _withdraw(path: Path, dto: dict) -> None:
    file = _file(path)
    with file.locked(write=True) as fd:
        old = file.read(fd)
        if old is not None:
            if old != _encode(dto):
                raise UnknownOutcome("published resource differs")
            os.unlink(path.name, dir_fd=fd)
            os.fsync(fd)


def child_directory(parent: Path, name: str) -> Path:
    with _directory(parent, trusted_parents=True) as fd:
        with suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=fd)
        os.fsync(fd)
    child = parent / name
    require_private_settings_root(child)
    return child


class Plan(_Strict):
    fresh_attribution: FreshAttribution | None = Field(default=None, exclude_if=lambda v: v is None)
    version: Literal[1] = 1
    subject: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    claim: str = Field(pattern=r"^[0-9a-f]{24}$")
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    binding_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    pg_password: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    nats_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    standby_database: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    storage_port: int = Field(ge=1024, le=65535, strict=True)
    gateway_port: int = Field(ge=1024, le=65535, strict=True)
    nats_port: int = Field(ge=1024, le=65535, strict=True)

    @property
    def storage_url(self) -> str:
        return f"http://127.0.0.1:{self.storage_port}"

    @property
    def gateway_url(self) -> str:
        return f"http://127.0.0.1:{self.gateway_port}"

    @property
    def name(self) -> str:
        return "ear_c32_" + self.claim


@dataclass(frozen=True)
class Lane:
    plan: Plan
    root: Path

    @property
    def profile_file(self) -> Path:
        return self.root / "model-profile" / "profile.json"


@dataclass(frozen=True)
class VerifiedLane:
    storage_token: str = field(repr=False)


class LaneBackend(Protocol):
    def __call__(self, lane: Lane, check: Callable[[], None]) -> VerifiedLane:
        """Run bounded trusted stock preparation, checking lifecycle before new side effects."""
        ...


class MappedLayoutBackend(Protocol):
    """Trusted code, never a request or an inventory-supplied launcher.

    resource_root is the host source of the API's mapped resources, not the
    host plan/lock root. Verify the same live API view (including lifecycle,
    registry, resources, policy and public origin) before allowing operations.
    The caller supplies a service backend for those exact split binds.
    """

    @property
    def resource_root(self) -> Path: ...

    def check_view(self, inventory: HostInventory) -> None: ...
    def require_unclaimed(self, subject: str) -> None:
        """Require both the descriptor and mapped subject directory to be absent."""
        ...

    def prepare(self, plan: Plan) -> None: ...
    def verify(self, plan: Plan) -> None:
        """Read-only verification of the exact layout/claim, never prepare or arm."""
        ...

    def publish(self, plan: Plan, verified: VerifiedLane) -> None:
        """Write the exact API DTO and CAS pending to ready in the mapped view."""
        ...


class Directory(Protocol):
    def pending_initializations(self) -> Iterable[str]: ...
    def runtime_status(self, subject: str) -> tuple[str, str]: ...
    def finish_initialization(self, subject: str, *, ready: bool) -> bool: ...


def _mapped_fingerprint(inventory: HostInventory | PortableInventory, resource_root: Path) -> str:
    # A different mapping or a legacy run must not use an existing mapped plan
    # to provision a second physical lane. No files inside mapped roots are read.
    roots = (
        inventory.managed_runtime_resources_directory,
        inventory.account_directory_file.parent,
        inventory.managed_runtime_directory,
        inventory.policy_root,
        resource_root,
    )
    identities = []
    for path in roots:
        with _directory(path, metadata_only=True) as fd:
            info = os.fstat(fd)
            identities.append((str(path), info.st_dev, info.st_ino, info.st_uid, info.st_gid))
    return hashlib.sha256(
        _encode({"mapped_layout": 1, "inventory": inventory.fingerprint(), "roots": identities})
    ).hexdigest()


def _standby_pool(control: Path) -> Path:
    return control.parent / ("." + control.name + "-standby-db-v1")


def _plan(
    path: Path,
    subject: str,
    inventory: HostInventory | PortableInventory,
    *,
    layout: MappedLayoutBackend | None = None,
    standby_database: bool = False,
    fresh_attribution: FreshAttribution | None = None,
) -> Plan:
    if isinstance(inventory, PortableInventory) and (
        layout is not None or standby_database or fresh_attribution is not None
    ):
        raise ValueError("portable accounts require a dedicated cold plan")
    existing = read_document(path)
    fingerprint = (
        inventory.fingerprint()
        if layout is None
        else _mapped_fingerprint(inventory, layout.resource_root)
    )
    if existing is not None:
        plan = Plan.model_validate(existing)
        if plan.subject != subject or plan.fingerprint != fingerprint:
            raise UnknownOutcome("lane plan mismatch")
        return plan
    if any(path.parent.iterdir()):
        raise UnknownOutcome("unexpected resources without a lane plan")
    if not standby_database and os.path.lexists(
        _standby_pool(inventory.managed_runtime_resources_directory)
        / "claims"
        / (subject + ".json")
    ):
        raise UnknownOutcome("unresolved standby assignment; refuse a replacement lane")
    if layout is None:
        published = inventory.managed_runtime_directory / (subject + ".json")
        if read_document(published) is not None:
            raise UnknownOutcome("binding exists without its lane plan")
    else:
        layout.require_unclaimed(subject)
    reserved = {
        80
        if inventory.public_origin == "http://127.0.0.1"
        else int(inventory.public_origin.rsplit(":", 1)[1])
    }
    for sibling in path.parent.parent.iterdir():
        if sibling == path.parent:
            continue
        require_private_settings_root(sibling)
        previous = read_document(sibling / "plan.json")
        if previous is not None:
            info = Plan.model_validate(previous)
            reserved.update((info.storage_port, info.gateway_port, info.nats_port))
    # A rival later occupying a pinned port means a closed lane, not a rebind.
    with ExitStack() as stack:
        ports = []
        for _ in range(64):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            if port not in reserved:
                ports.append(port)
            if len(ports) == 3:
                break
        if len(ports) != 3:
            raise RuntimeError("no distinct loopback ports available")
        plan = Plan(
            fresh_attribution=fresh_attribution,
            subject=subject,
            claim=secrets.token_hex(12),
            fingerprint=fingerprint,
            binding_token=secrets.token_urlsafe(32),
            pg_password=secrets.token_urlsafe(32),
            nats_token=secrets.token_urlsafe(32),
            storage_port=ports[0],
            gateway_port=ports[1],
            nats_port=ports[2],
        )
        if standby_database:
            assert isinstance(inventory, HostInventory)
            from standby_db import take

            acquired = take(inventory, path.parent, plan, layout=layout, reserved_ports=reserved)
            if acquired is not None:
                return acquired
        write_document(path, plan.model_dump(mode="json"))
    return plan


def _intake_receipt(lane: Lane, *, optional: bool = False) -> dict | None:
    receipt = read_document(lane.root / "intake.json")
    if receipt is None and optional:
        return None
    if receipt is not None and receipt.get("claim") == lane.plan.claim:
        version = receipt.get("version")
        if type(version) is int and version == 1 and receipt.keys() == {"version", "claim"}:
            return receipt
        if (
            type(version) is int
            and version == 2
            and receipt.keys() == {"version", "claim", "provisioned"}
            and type(receipt["provisioned"]) is bool
        ):
            return receipt
    raise UnknownOutcome("missing or changed module binding")


def restore_modules(lane: Lane) -> None:
    """Host-only portable restore, after verifying the immutable published descriptor."""
    receipt = _intake_receipt(lane)
    assert receipt is not None
    adapter = builtins.provider("recording_upload")
    spool = lane.root / "spool"
    if receipt.get("provisioned", True):
        # Neither uninstall nor a missing DB is permission to create a new queue.
        require_private_settings_root(spool)
        if not (spool / "intake.sqlite3").is_file():
            raise UnknownOutcome("recording intake disappeared")
        if adapter is not None:
            adapter.provision(spool, fresh=False)
        return

    # Only an explicitly deferred lane may be extended. Never adopt a partial
    # installation, alias or foreign queue. Hold the receipt lock across the
    # one-way transition; no API request may provision account resources.
    require_private_settings_root(lane.profile_file.parent)
    marker = _file(lane.root / "intake.json")
    with marker.locked(write=True) as fd:
        if marker.read(fd) != _encode(receipt) or os.path.lexists(spool):
            raise UnknownOutcome("unverified deferred resource")
        if adapter is not None:
            os.mkdir("spool", 0o700, dir_fd=fd)
            os.fsync(fd)
            require_private_settings_root(spool)
            adapter.provision(spool, fresh=True)
            marker.write(fd, _encode(receipt | {"provisioned": True}))


def _provision_modules(lane: Lane, inventory: HostInventory | PortableInventory) -> None:
    receipt = _intake_receipt(lane, optional=True)
    if isinstance(inventory, PortableInventory) and receipt is not None:
        restore_modules(lane)
        return
    adapter = builtins.provider("recording_upload")
    if adapter is None:
        if not isinstance(inventory, PortableInventory) or os.path.lexists(lane.root / "spool"):
            raise UnknownOutcome("required recording provider unavailable")
        write_document(
            lane.root / "intake.json",
            {"version": 2, "claim": lane.plan.claim, "provisioned": False},
        )
        return
    adapter.provision(child_directory(lane.root, "spool"), fresh=receipt is None)
    write_document(lane.root / "intake.json", {"version": 1, "claim": lane.plan.claim})


def _layout(lane: Lane, inventory: HostInventory | PortableInventory) -> None:
    for name in (
        "model-profile",
        "scratch",
        "worker-policy",
        "extraction-state",
        "gateway",
    ):
        child_directory(lane.root, name)
    _provision_modules(lane, inventory)
    write_document(
        lane.root / "runtime.json",
        {
            "subject": lane.plan.subject,
            "policy_root": str(inventory.policy_root),
        },
    )
    if RuntimeLane.load(lane.root / "runtime.json").project() != "projected":
        raise RuntimeError("worker policy unavailable")
    if inventory.materials_policy_file is not None:
        # The adapter uses this module's protected file and layout helpers.
        from provision_materials import provision_materials

        provision_materials(lane, inventory.materials_policy_file)


def _require_control_lane(lane: Lane) -> None:
    for part in ("spool", "model-profile", "intake.json"):
        try:
            (lane.root / part).lstat()
        except FileNotFoundError:
            continue
        raise UnknownOutcome("host control lane contains API resources")


def _prepare_mapped(lane: Lane, layout: MappedLayoutBackend) -> None:
    _require_control_lane(lane)
    attempt = lane.root / "layout-attempt.json"
    expected = {"version": 1, "claim": lane.plan.claim}
    previous = read_document(attempt)
    if previous is None:
        # Persist intent before crossing the process boundary. A lost result,
        # missing mapped directory, or missing receipt must never re-arm it.
        write_document(attempt, expected)
        try:
            layout.prepare(lane.plan)
        except Exception:
            pass  # Only exact read-only verification can resolve this attempt.
        else:
            return
    elif _encode(previous) != _encode(expected):
        raise UnknownOutcome("mapped layout attempt differs")
    try:
        layout.verify(lane.plan)
    except Exception:
        raise UnknownOutcome("mapped layout could not be verified") from None


def _publish_mapped(
    directory: Directory,
    layout: MappedLayoutBackend,
    lane: Lane,
    verified: VerifiedLane,
    check: Callable[[], None],
) -> PendingStatus:
    _require_control_lane(lane)
    if not _TOKEN.fullmatch(verified.storage_token):
        raise ValueError("invalid Storage credential")
    plan = lane.plan
    # Retries may verify an existing service, never publish a different identity.
    write_document(
        lane.root / "publication-attempt.json",
        {
            "version": 1,
            "claim": plan.claim,
            "storage_digest": hashlib.sha256(verified.storage_token.encode()).hexdigest(),
        },
    )
    check()
    # Only the mapped helper may publish or run the pending-to-ready CAS.
    # No second call or compensating withdrawal on a lost result. The same
    # authoritative directory is read even if the helper reports success.
    ack = False
    try:
        layout.publish(plan, verified)
        ack = True
    except Exception:
        pass
    try:
        current = directory.runtime_status(plan.subject)
    except Exception:
        raise UnknownOutcome("mapped readiness could not be read back") from None
    if current == ("active", "ready"):
        return "ready"
    if current != ("active", "pending"):
        return "stopped"
    if not ack:
        # A later pass must verify the same layout and services before replay.
        return "retry"
    raise UnknownOutcome("mapped publication did not attest readiness")


def _dto(lane: Lane, inventory: HostInventory | PortableInventory, verified: VerifiedLane) -> dict:
    if not _TOKEN.fullmatch(verified.storage_token):
        raise ValueError("invalid Storage credential")
    # This never-issued token is solely the legacy Settings binding slot. The
    # directory, not this token, is the managed login authority.
    account = {
        "public_origin": inventory.public_origin,
        "storage_url": lane.plan.storage_url,
        "recording_intake_root": str(lane.root / "spool"),
        "recording_intake_owner": lane.plan.subject,
        "bindings": [
            {
                "subject": lane.plan.subject,
                "role": "user",
                "token": lane.plan.binding_token,
                "storage_token": verified.storage_token,
            }
        ],
    }
    Settings.model_validate(account)
    descriptor = {"version": 1, "account": account, "model_profile_file": str(lane.profile_file)}
    if isinstance(inventory, PortableInventory):
        receipt = _intake_receipt(lane)
        assert receipt is not None
        if receipt["version"] == 2:
            # Installation changes only a private receipt, never the published identity.
            return descriptor | {"version": 2, "claim": lane.plan.claim}
    return descriptor


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    with _directory(path, trusted_parents=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def reconcile_once(
    config: HostConfig | PortableConfig,
    directory: Directory,
    backend: LaneBackend,
    *,
    stopping: Callable[[], bool] = lambda: False,
    layout: MappedLayoutBackend | None = None,
) -> dict[str, PendingStatus]:
    """Replay only the same plan. Never delete account data or claim disabled work.

    With a mapped layout, inventory.managed_runtime_resources_directory is the
    host-only control root. Pass the matching lifecycle view and a split-aware
    service verifier, not the stock same-UID LocalLaneBackend.
    """
    if not config.enabled:
        return {}
    inventory = config.inventory
    if inventory is None:
        raise ValueError("enabled provisioning requires an inventory")
    resources = inventory.managed_runtime_resources_directory
    if layout is None:
        inventory.check_paths()
    else:
        if isinstance(inventory, PortableInventory):
            raise ValueError("portable accounts cannot use mapped host bindings")
        if inventory.materials_policy_file is not None:
            raise ValueError("mapped materials bindings are not supported")
        mapped_root = layout.resource_root
        if not isinstance(mapped_root, Path):
            raise ValueError("mapped resources require their own root")
        inventory.check_paths(mapped_resource_root=mapped_root)
    results: dict[str, PendingStatus] = {}
    with _locked(resources):
        if layout is not None:
            assert isinstance(inventory, HostInventory)
            layout.check_view(inventory)
        for subject in directory.pending_initializations():
            if stopping():
                break
            if not isinstance(subject, str) or not _SUBJECT.fullmatch(subject):
                raise ValueError("invalid pending subject")
            if subject in results:
                continue
            try:
                results[subject] = _reconcile_lane(
                    inventory,
                    directory,
                    backend,
                    subject,
                    stopping,
                    layout,
                    config.standby_database,
                    config.fresh_attribution,
                )
            except Stopped:
                results[subject] = "stopped"
            except UnknownOutcome:
                results[subject] = "unknown"
            except Exception:
                results[subject] = "retry"
    return results


def _reconcile_lane(
    inventory: HostInventory | PortableInventory,
    directory: Directory,
    backend: LaneBackend,
    subject: str,
    stopping: Callable[[], bool],
    layout: MappedLayoutBackend | None = None,
    standby_database: bool = False,
    fresh_attribution: FreshAttribution | None = None,
) -> PendingStatus:
    lifecycle, init = directory.runtime_status(subject)

    def check() -> None:
        if stopping() or directory.runtime_status(subject) != (lifecycle, init):
            raise Stopped

    if lifecycle != "active" or init != "pending":
        return "stopped"
    check()
    resources = inventory.managed_runtime_resources_directory
    root = child_directory(resources, subject)
    lane = Lane(
        _plan(
            root / "plan.json",
            subject,
            inventory,
            layout=layout,
            standby_database=standby_database,
            fresh_attribution=fresh_attribution,
        ),
        root,
    )
    check()
    if layout is None:
        _layout(lane, inventory)
    else:
        _prepare_mapped(lane, layout)
        check()
        child_directory(lane.root, "extraction-state")
    check()
    verified = backend(lane, check)
    check()
    if layout is not None:
        return _publish_mapped(directory, layout, lane, verified, check)
    dto = _dto(lane, inventory, verified)
    target = inventory.managed_runtime_directory / (subject + ".json")
    write_document(target, dto)
    try:
        check()
    except Stopped:
        _, current_init = directory.runtime_status(subject)
        if current_init != "ready":
            _withdraw(target, dto)
        raise
    # A lost response is not a negative ack: don't retract a possibly-ready
    # descriptor or create another lane.
    try:
        finished = directory.finish_initialization(subject, ready=True)
    except Exception:
        try:
            current = directory.runtime_status(subject)
        except Exception:
            raise UnknownOutcome("directory readiness could not be read back") from None
        if current[1] == "ready":
            return "ready"
        if current != (lifecycle, init):
            _withdraw(target, dto)
            return "stopped"
        raise
    current = directory.runtime_status(subject)
    if current[1] == "ready":
        return "ready"
    if not finished and current != (lifecycle, init):
        _withdraw(target, dto)
        return "stopped"
    raise UnknownOutcome("directory did not attest readiness")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--once", action="store_true", required=True)
    args = parser.parse_args()
    stopped = False

    def stop(_signal: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop)
    os.umask(0o077)
    try:
        raw = read_document(args.config)
        if raw is None:
            raise ValueError("missing host configuration")
        config = HostConfig.model_validate(raw)
        if not config.enabled:
            print('{"status":"disabled"}')
            return 0
        inventory = config.inventory
        if inventory is None:
            raise ValueError("missing inventory")
        from provision_local import LocalLaneBackend

        for name in tuple(os.environ):
            if name.startswith("PG"):
                del os.environ[name]
        results = reconcile_once(
            config,
            AccountDirectory(inventory.account_directory_file),
            LocalLaneBackend(inventory),
            stopping=lambda: stopped,
        )
        print(
            json.dumps(
                {"status": "stopped" if stopped else "done", "lanes": results}, sort_keys=True
            )
        )
        return 1 if stopped or any(v in {"retry", "unknown"} for v in results.values()) else 0
    except (OSError, ValueError, RuntimeError, GatewayError, AttributeError):
        print('{"status":"unavailable"}')
        return 1


if __name__ == "__main__":
    # The concrete backend imports these interfaces by module name. The CLI
    # must catch the same exception classes as import-based callers.
    sys.modules.setdefault("provision_accounts", sys.modules[__name__])
    raise SystemExit(main())
