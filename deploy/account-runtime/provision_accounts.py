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

from ear_adapter.recording_intake import RecordingIntake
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
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

_LIMIT = 65536
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_CODE = "provision_unavailable"
PendingStatus = Literal["ready", "stopped", "retry", "unknown"]
NatsDockerMode = Literal["system", "rootless-nats-test"]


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


class HostInventory(_Strict):
    account_directory_file: Path
    managed_runtime_directory: Path
    managed_runtime_resources_directory: Path
    policy_root: Path
    public_origin: str = Field(pattern=r"^http://127\.0\.0\.1:[1-9][0-9]{0,4}$")
    postgres_admin_dsn: SecretStr
    nats_image: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    approved_model_base_urls: tuple[str, ...] = Field(min_length=1, max_length=32)
    recording: Recording
    max_lanes: int = Field(default=8, ge=1, le=16, strict=True)
    materials_policy_file: Path | None = None
    nats_docker_mode: NatsDockerMode = "system"

    @model_serializer(mode="wrap")
    def serialize(self, serialize: SerializerFunctionWrapHandler) -> dict:
        # Preserve the old serialized inventory and fingerprints, including explicit system mode.
        payload = serialize(self)
        if self.nats_docker_mode == "system":
            payload.pop("nats_docker_mode", None)
        return payload

    @model_validator(mode="after")
    def validate_fixed(self) -> Self:
        if int(self.public_origin.rsplit(":", 1)[1]) > 65535:
            raise ValueError("invalid public origin")
        urls = self.approved_model_base_urls
        if tuple(map(approved_base, urls)) != urls or len(set(urls)) != len(urls):
            raise ValueError("invalid model allowlist")
        return self

    def require_managed_nats(self) -> None:
        if self.nats_docker_mode != "system":
            raise ValueError("rootless Docker is only for disposable NATS tests")

    def check_paths(self) -> None:
        self.require_managed_nats()
        roots = (
            self.account_directory_file.parent,
            self.managed_runtime_directory,
            self.managed_runtime_resources_directory,
            self.policy_root,
        )
        for root in roots:
            require_private_settings_root(root)
        if not self.account_directory_file.name:
            raise ValueError("invalid account directory file")
        policy = self.materials_policy_file
        if policy is not None:
            require_private_settings_root(policy.parent)
        require_disjoint_settings((), None, roots, (policy,) if policy is not None else ())

    def fingerprint(self) -> str:
        # Omission preserves the fingerprints of existing materials-off plans.
        exclude = {"materials_policy_file"} if self.materials_policy_file is None else None
        payload = self.model_dump_json(exclude=exclude).encode()
        return hashlib.sha256(
            payload + b"\0" + self.postgres_admin_dsn.get_secret_value().encode()
        ).hexdigest()


class HostConfig(_Strict):
    version: Literal[1] = 1
    enabled: bool = Field(default=False, strict=True)
    inventory: HostInventory | None = None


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
    version: Literal[1] = 1
    subject: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    claim: str = Field(pattern=r"^[0-9a-f]{24}$")
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    binding_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    pg_password: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
    nats_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)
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


class Directory(Protocol):
    def pending_initializations(self) -> Iterable[str]: ...
    def runtime_status(self, subject: str) -> tuple[str, str]: ...
    def finish_initialization(self, subject: str, *, ready: bool) -> bool: ...


def _plan(path: Path, subject: str, inventory: HostInventory) -> Plan:
    existing = read_document(path)
    fingerprint = inventory.fingerprint()
    if existing is not None:
        plan = Plan.model_validate(existing)
        if plan.subject != subject or plan.fingerprint != fingerprint:
            raise UnknownOutcome("lane plan mismatch")
        return plan
    if any(path.parent.iterdir()):
        raise UnknownOutcome("unexpected resources without a lane plan")
    published = inventory.managed_runtime_directory / (subject + ".json")
    if read_document(published) is not None:
        raise UnknownOutcome("binding exists without its lane plan")
    reserved = {int(inventory.public_origin.rsplit(":", 1)[1])}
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
        write_document(path, plan.model_dump(mode="json"))
    return plan


def _layout(lane: Lane, inventory: HostInventory) -> None:
    for name in (
        "spool",
        "model-profile",
        "scratch",
        "worker-policy",
        "extraction-state",
        "gateway",
    ):
        child_directory(lane.root, name)
    spool_path = lane.root / "spool"
    spool = RecordingIntake(spool_path)
    receipt = lane.root / "intake.json"
    if read_document(receipt) is None:
        spool.arm_new_uploads()
        write_document(receipt, {"version": 1, "claim": lane.plan.claim})
    if not (spool_path / "intake.sqlite3").is_file():
        raise UnknownOutcome("recording intake disappeared")
    spool._cutover()  # Read the stock persisted watermark, never move it on retry.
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


def _dto(lane: Lane, inventory: HostInventory, verified: VerifiedLane) -> dict:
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
    return {"version": 1, "account": account, "model_profile_file": str(lane.profile_file)}


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    with _directory(path, trusted_parents=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def reconcile_once(
    config: HostConfig,
    directory: Directory,
    backend: LaneBackend,
    *,
    stopping: Callable[[], bool] = lambda: False,
) -> dict[str, PendingStatus]:
    """Replay only the same plan. Never delete account data or claim disabled work."""
    if not config.enabled:
        return {}
    inventory = config.inventory
    if inventory is None:
        raise ValueError("enabled provisioning requires an inventory")
    inventory.check_paths()
    resources = inventory.managed_runtime_resources_directory
    results: dict[str, PendingStatus] = {}
    with _locked(resources):
        for subject in directory.pending_initializations():
            if stopping():
                break
            if not isinstance(subject, str) or not _SUBJECT.fullmatch(subject):
                raise ValueError("invalid pending subject")
            if subject in results:
                continue
            try:
                results[subject] = _reconcile_lane(inventory, directory, backend, subject, stopping)
            except Stopped:
                results[subject] = "stopped"
            except UnknownOutcome:
                results[subject] = "unknown"
            except Exception:
                results[subject] = "retry"
    return results


def _reconcile_lane(
    inventory: HostInventory,
    directory: Directory,
    backend: LaneBackend,
    subject: str,
    stopping: Callable[[], bool],
) -> PendingStatus:
    lifecycle, init = directory.runtime_status(subject)

    def check() -> None:
        if stopping() or directory.runtime_status(subject) != (lifecycle, init):
            raise Stopped

    if lifecycle != "active" or init != "pending":
        return "stopped"
    check()
    resources = inventory.managed_runtime_resources_directory
    root = resources / subject
    if not root.exists() and len(list(resources.iterdir())) >= inventory.max_lanes:
        return "retry"
    root = child_directory(resources, subject)
    lane = Lane(_plan(root / "plan.json", subject, inventory), root)
    check()
    _layout(lane, inventory)
    check()
    verified = backend(lane, check)
    check()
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
