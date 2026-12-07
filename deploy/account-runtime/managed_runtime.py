#!/usr/bin/env python3
"""Opt-in C32 Linux host service (see provision_handoff.md for inventory).

Install once in the trusted Ear environment. Pre-create a persistent private
sibling slot directory and initialize it exactly once with managed_dispatch.py
--init. Then run this script with --config, --slot-directory and --serve (or
--once for a single pass). No per-account commands. Keep the inventory, slot,
owner lock and lane resources together. Do not run the standalone provisioner,
dispatcher or stock workers on the same inventory while this service owns it.

The split-UID mode is separate: a reviewed local wrapper calls main(...,
mapped=MappedRuntime(...)) with --mapped. The flag alone cannot start it.
Use a dedicated private host parent for the control root and its preinitialized
FairSlot sibling; the owner lock/binding live in that parent, outside API mounts.

For a user systemd service use the absolute Python/script/config/slot paths,
UMask=0077, Restart=on-failure, KillMode=process and TimeoutStopSec=infinity.
Signal the supervisor PID, never kill the service group to stop in-flight work.
Shutdown drains synchronous admitted work; the stock prerequisite services and
all persistent state remain in place. This is not a production cutover tool.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from itertools import islice
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Protocol

import managed_module_tick
import mapped_recording
import recording_slot
from ear_api.account_directory import AccountDirectory
from ear_api.dynamic_accounts import endpoint
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_extraction.orchestration import CONSUMER
from existing_accounts import ExistingBinding
from fair_slot import Binding, FairSlot, Readiness, ReadinessUnknown, SlotBusy, SlotHeld, Snapshot
from managed_directory_client import Lifecycle, ManagedDirectoryClient
from managed_dispatch import _RECORDING_OK, _document, _slot, _token, mvp_worker
from provision_accounts import (
    HostConfig,
    HostInventory,
    Lane,
    LaneBackend,
    MappedLayoutBackend,
    Plan,
    Stopped,
    UnknownOutcome,
    VerifiedLane,
    _dto,
    _mapped_fingerprint,
    _require_control_lane,
    reconcile_once,
    write_document,
)
from provision_local import _OWNERS, LocalLaneBackend, _attribution_files
from standby_slot import StandbySlot

_READY = ("active", "ready")
_LOCK = "managed-runtime.lock"
_BINDING = "managed-runtime-owner.json"
_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_POLL = 1.0
_RETRY = 30.0
_REVERIFY = 120.0


def _directory_stamp(path: Path) -> tuple[int, ...] | None:
    try:
        st = path.stat(follow_symlinks=False)
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns


def _wait_for_account_change(stop: Event, path: Path, before: tuple[int, ...] | None) -> bool:
    """Sleep up to one normal poll. Only stat the directory on short ticks."""
    if before is None:
        return stop.wait(_POLL)
    deadline = monotonic() + _POLL
    while not stop.is_set():
        now = _directory_stamp(path)
        remaining = deadline - monotonic()
        if now is None:
            return stop.wait(max(0, remaining))
        if now != before or remaining <= 0:
            break  # A hint starts a normal authenticated scan, never an admission.
        if stop.wait(min(0.05, remaining)):
            return True
    return stop.is_set()


class _InitializationWake:
    """Scheduling hint only; never read the API-owned account file on the host.

    An AccountDirectory write atomically replaces a child of this directory. Take
    the first stamp BEFORE the ordinary pending scan, not after it. Even when
    directory metadata is unavailable/coarse, the normal per-pass scan remains;
    a bounded recheck also covers long idle verification passes on those filesystems.
    """

    def __init__(self, directory: Path, pending: Callable[[], bool]) -> None:
        self.directory = directory
        self.pending = pending
        self.stamp = _directory_stamp(directory)
        self.again = monotonic() + 4.0
        self.requested = False

    def due(self) -> bool:
        if self.requested:
            return True
        stamp = _directory_stamp(self.directory)
        if stamp == self.stamp and monotonic() < self.again:
            return False
        # Capture before the authoritative probe so a concurrent change is not lost.
        self.stamp = stamp
        # A failed hint grants nothing and does not bypass any normal checks.
        with suppress(Exception):
            self.requested = self.pending()
        self.again = monotonic() + 4.0
        return self.requested


class OwnerBusy(RuntimeError):
    """Another host service owns this inventory; do not touch the slot."""


def _owner(inventory: HostInventory):
    # Scope ownership to the account directory, not to a caller's choice of
    # slot path. This is independent of the resources flock in reconcile_once
    # and of the slot.lock acquired by recording dispatch and recovery tooling.
    account_file = inventory.account_directory_file
    if account_file.name in {_LOCK, _BINDING}:
        raise ValueError("reserved runtime ownership path")
    return _owner_lock(account_file.parent)


@contextmanager
def _owner_lock(root: Path) -> Iterator[None]:
    with _directory(root, trusted_parents=True) as parent:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("owner lock requires a private directory")
        fd = os.open(
            _LOCK,
            os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=parent,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise ValueError("unsafe runtime owner lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OwnerBusy from None
            current = os.stat(_LOCK, dir_fd=parent, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("runtime owner lock changed")
            yield
        finally:
            os.close(fd)


@dataclass(frozen=True)
class Report:
    status: str
    provisioning: dict[str, str] = field(default_factory=dict)
    prerequisites: dict[str, str] = field(default_factory=dict)
    recording: str | None = None
    recording_lane: str | None = None
    extraction: dict[str, str] = field(default_factory=dict)
    modules: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)


@dataclass(frozen=True, repr=False)
class _Work:
    lane: Lane
    config: mvp_worker.Settings
    tokens: tuple[str, ...]
    receipt_stats: tuple[tuple[int, ...], ...]

    @property
    def keys(self) -> tuple[str | int, ...]:
        plan = self.lane.plan
        return (
            plan.claim,
            plan.storage_port,
            plan.gateway_port,
            plan.nats_port,
            plan.binding_token,
            plan.pg_password,
            plan.nats_token,
            *self.tokens,
        )


# Watch verified resource identity, not DB contents or append-heavy file sizes.
# Attest again after a bounded interval even if these local files have not changed.
def _receipt_stats(lane: Lane) -> tuple[tuple[int, ...], ...]:
    root = lane.root
    result = []
    for name in (
        "database.json",
        "postgres-cluster.json",
        "broker.json",
        "nats/server.conf",
        "services.json",
        "intake.json",
        "managed-notes-rule.json",
        *(
            f"identities/{role}{tail}.json"
            for role in _lane_roles(lane)
            for tail in ("", ".intent")
        ),
    ):
        info = (root / name).lstat()
        result.append((info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns))
    for name in ("nats/data", "gateway/journal.sqlite3", "spool/intake.sqlite3"):
        info = (root / name).lstat()
        result.append((info.st_dev, info.st_ino, info.st_mode))
    return tuple(result)


_ROLES = ("api_user", "recording", "extraction", "llm_gateway")


def _lane_roles(lane):
    return (*_ROLES, *_OWNERS) if lane.plan.fresh_attribution is not None else _ROLES


def _work(inventory: HostInventory, lane: Lane) -> _Work:
    root, plan = lane.root, lane.plan
    receipts = _receipt_stats(lane)
    tokens = tuple(_token(lane, role) for role in _lane_roles(lane))
    if _document(inventory.managed_runtime_directory / (plan.subject + ".json")) != _dto(
        lane, inventory, VerifiedLane(tokens[0])
    ):
        raise UnknownOutcome("managed publication mismatch")
    rule = _document(root / "managed-notes-rule.json")
    cfg = mvp_worker.Settings.model_validate(_document(root / "extraction.json"))
    notes = cfg.managed_recording_notes
    if (
        cfg.module != "extraction"
        or cfg.storage_url != plan.storage_url
        or cfg.gateway_url != plan.gateway_url
        or cfg.state_dir != str(root / "extraction-state")
        or cfg.journal_namespace != plan.subject
        or cfg.storage_token.get_secret_value() != tokens[2]
        or cfg.consumer != CONSUMER
        or cfg.model != "default"
        or cfg.schedule is not None
        or notes is None
        or notes.rule_id != rule.get("rule_id")
        or notes.adapter_version != inventory.recording.adapter_version
        or cfg.max_jobs_per_tick != 1
        or cfg.max_events_per_tick != 1
    ):
        raise UnknownOutcome("managed extraction binding mismatch")
    require_private_settings_root(root / "extraction-state")
    return _Work(lane, cfg, tokens, receipts)


class _Pending:
    """Bound repeated provision faults without repeating an unknown operation."""

    def __init__(
        self,
        directory: AccountDirectory | ManagedDirectoryClient,
        deferred: dict[str, tuple[str, float]],
        excluded: frozenset[str] = frozenset(),
    ):
        self.directory = directory
        self.deferred = deferred
        self.excluded = excluded

    def pending_initializations(self) -> tuple[str, ...]:
        # Reconcile uses a fresh snapshot under its own resources lock.
        now = monotonic()
        return tuple(
            subject
            for subject in self.directory.pending_initializations()
            if subject not in self.excluded
            and (subject not in self.deferred or self.deferred[subject][1] <= now)
        )

    def runtime_status(self, subject: str) -> tuple[str, str]:
        return self.directory.runtime_status(subject)

    def finish_initialization(self, subject: str, *, ready: bool) -> bool:
        if ready and isinstance(self.directory, ManagedDirectoryClient):
            raise ValueError("only mapped publication may commit ready")
        return self.directory.finish_initialization(subject, ready=ready)


@dataclass(frozen=True, repr=False)
class MappedWork:
    """Exact verified launch binding for one host plan; never from API input.

    recording_probe is bounded/read-only: check live bind, policy and worker
    readiness, returning UNKNOWN if uncertain. extraction_tick is synchronous
    and must enforce admission in the authoritative view; permit is only a
    host veto, not a grant. Neither callback may detach work.
    """

    recording_argv: tuple[str, ...]
    recording_probe: Callable[[], Readiness]
    extraction_tick: Callable[[Event, Callable[[], bool]], bool]
    modules: dict[str, dict[str, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            type(self.recording_argv) is not tuple
            or not self.recording_argv
            or any(type(arg) is not str or not arg or "\0" in arg for arg in self.recording_argv)
            or Path(self.recording_argv[0]).anchor != "/"
            or not callable(self.recording_probe)
            or not callable(self.extraction_tick)
        ):
            raise ValueError("invalid mapped lane launch binding")


class ExistingAccountSource(Protocol):
    @property
    def subjects(self) -> frozenset[str]: ...

    def load(self) -> dict[str, ExistingBinding]: ...


@dataclass(frozen=True, repr=False)
class ExistingRuntime:
    """Trusted local binding plus live verifier; no commands come from JSON.

    Effectful work must attest retained Storage/Publisher, Gateway journal/live
    owner and exclusion of legacy triggers. Read-only empty-spool/disabled work
    can instead prove no effects under the original locks; it is NOT a live
    service attestation. Both use authoritative policy/lifecycle checks. A file
    pin alone never suffices to grant effectful recording or extraction.
    """

    accounts: ExistingAccountSource
    verify_ready: Callable[[ExistingBinding, Callable[[], None]], MappedWork]

    def resolve(self, binding: ExistingBinding, check: Callable[[], None]) -> MappedWork:
        def verify() -> None:
            check()
            if self.accounts.load()[binding.subject] != binding:
                raise UnknownOutcome("existing binding changed")
            check()

        verify()
        work = self.verify_ready(binding, check)
        verify()
        if not isinstance(work, MappedWork):
            raise UnknownOutcome("existing live binding unavailable")

        def probe() -> Readiness:
            try:
                verify()
                result = work.recording_probe()
                verify()
                return result
            except Exception:
                return Readiness.UNKNOWN

        def tick(stop: Event, permit: Callable[[], bool]) -> bool:
            def guarded() -> bool:
                try:
                    verify()
                    return not stop.is_set() and permit() is True
                except Exception:
                    return False

            return work.extraction_tick(stop, guarded) if guarded() else False

        return MappedWork(work.recording_argv, probe, tick, work.modules)


class MappedRuntimeBackend(LaneBackend, Protocol):
    def check_launches(
        self,
        inventory: HostInventory,
        directory: ManagedDirectoryClient,
        layout: MappedLayoutBackend,
    ) -> bool:
        """Attest the exact live lifecycle/layout view and reviewed service/worker launch paths.

        Check host UID/GID maps, bind identity and posture, pinned executables,
        and available isolation/transport. No side effects or browser control.
        """
        ...

    def verify_ready(self, lane: Lane, check: Callable[[], None]) -> MappedWork:
        """Verify the exact publication, split services, role identities and worker bindings.

        Do not provision/arm again. Reject conflicting bindings. Call check before
        doing work and before returning the bound launchers.
        """
        ...


@dataclass(frozen=True, repr=False)
class MappedRuntime:
    directory: ManagedDirectoryClient
    layout: MappedLayoutBackend
    backend: MappedRuntimeBackend
    existing: ExistingRuntime | None = None
    static_subjects: Callable[[], frozenset[str]] | None = None

    def reserved_subjects(self) -> frozenset[str]:
        subjects = (
            self.static_subjects()
            if self.static_subjects is not None
            else (self.existing.accounts.subjects if self.existing is not None else frozenset())
        )
        if (
            type(subjects) is not frozenset
            or any(type(s) is not str or not _SUBJECT.fullmatch(s) for s in subjects)
            or (self.static_subjects is not None and len(subjects) != 2)
        ):
            raise ValueError("static account view unavailable")
        if self.existing is not None and subjects != self.existing.accounts.subjects:
            raise ValueError("existing accounts differ from static API view")
        return subjects

    def check_launches(self, inventory: HostInventory) -> None:
        try:
            if (
                isinstance(self.directory, ManagedDirectoryClient)
                and callable(self.backend)
                and callable(self.backend.verify_ready)
                and self.backend.check_launches(inventory, self.directory, self.layout) is True
            ):
                self.layout.check_view(inventory)
                self.reserved_subjects()
                return
        except Exception:
            pass  # Do not expose configuration or command output.
        raise ValueError("mapped runtime launch paths not verified")


def _mapped_owner_root(inventory: HostInventory, resource_root: Path, slot: Path) -> Path:
    control = inventory.managed_runtime_resources_directory
    inventory.check_paths(mapped_resource_root=resource_root)
    parent = control.parent
    require_private_settings_root(parent)
    if slot.parent != parent or slot == control:
        raise ValueError("mapped recording slot must be a sibling of the host control root")
    require_disjoint_settings(
        (),
        None,
        (
            parent,
            inventory.account_directory_file.parent,
            inventory.managed_runtime_directory,
            inventory.policy_root,
            resource_root,
            *((inventory.storage_socket_root,) if inventory.storage_socket_root else ()),
        ),
        (),
    )
    return parent


class Runtime:
    """Serial host service; its public run() holds the owner lock through drain."""

    def __init__(
        self,
        config: HostConfig,
        slot_directory: Path,
        *,
        backend: LocalLaneBackend | None = None,
        mapped: MappedRuntime | None = None,
    ):
        if mapped is not None and backend is not None:
            raise ValueError("mapped runtime cannot use the legacy backend")
        self.mapped = mapped
        self.config = config
        self.slot_directory = slot_directory
        self.backend = backend
        self._verified: dict[str, tuple[_Work, float]] = {}
        self._retry: dict[str, tuple[str, float]] = {}
        self._pending: dict[str, tuple[str, float]] = {}
        self._standby = (
            StandbySlot(fresh_attribution=config.fresh_attribution) if config.standby_slot else None
        )
        self._rotate_modules = False
        self._resident = False
        self._module_cursor: tuple[str, str] | None = None

    def _extension_bindings(
        self, work: dict[str, MappedWork]
    ) -> tuple[managed_module_tick.Binding, ...]:
        extensions = self.config.module_extensions
        if extensions is None:
            return ()
        keys = {(b.subject, b.module_id): b for b in extensions.bindings if b.subject in work}
        if not keys or not self._rotate_modules:
            return tuple(
                keys.values()
            )  # explicit --once scans all, even across separate invocations.
        # Advance before permission/I/O. A disabled or disconnected binding must
        # not starve a different household. The cursor is not an execution lease.
        ordered = sorted(keys)
        prev = self._module_cursor
        key = next((k for k in ordered if prev is None or k > prev), ordered[0])
        self._module_cursor = key
        return (keys[key],)

    def run(self, *, serve: bool, stop: Event, report: Callable[[Report], None]) -> Report:
        if not self.config.enabled:
            result = Report("disabled")
        elif stop.is_set():
            result = Report("stopped")
        else:
            inventory = self.config.inventory
            if sys.platform != "linux" or inventory is None:
                raise ValueError("enabled runtime requires Linux and an inventory")
            # Never give one owner's successful proof to a later owner session.
            self._verified.clear()
            self._retry.clear()
            self._pending.clear()
            self._rotate_modules = serve
            self._resident = serve
            self._module_cursor = None
            mapped = self.mapped
            if mapped is None:
                if serve and self._standby is not None:
                    raise ValueError(
                        "resident standby slots require a fresh mapped API and protected UDS"
                    )
                if self.config.module_extensions is not None:
                    raise ValueError("external module tick bindings require mapped runtime")
                inventory.check_paths()
                owner_root = inventory.account_directory_file.parent
                owner = _owner(inventory)
            else:
                if inventory.materials_policy_file is not None:
                    raise ValueError("mapped materials bindings are not supported")
                if self.config.module_extensions is not None:
                    reserved_uids = {
                        0,
                        os.geteuid(),
                        inventory.api_host_uid,
                        mapped.layout.resource_root.stat().st_uid,
                    }
                    if os.geteuid() == 0 or any(
                        b.worker_uid in reserved_uids
                        for b in self.config.module_extensions.bindings
                    ):
                        raise ValueError("module workers require separate dedicated UIDs")
                owner_root = _mapped_owner_root(
                    inventory, mapped.layout.resource_root, self.slot_directory
                )
                owner = _owner_lock(owner_root)
            with owner, ExitStack() as session_cleanup:
                if mapped is None:
                    slot = _slot(inventory, self.slot_directory)
                    fingerprint = inventory.fingerprint()
                else:
                    mapped.check_launches(inventory)
                    require_private_settings_root(self.slot_directory)
                    slot = FairSlot(self.slot_directory, ())
                    fingerprint = _mapped_fingerprint(inventory, mapped.layout.resource_root)
                slot.pending()  # Never auto-initialize/reset a missing or damaged slot.
                info = self.slot_directory.stat()
                write_document(
                    owner_root / _BINDING,
                    {
                        "version": 1,
                        "slot_directory": str(self.slot_directory),
                        "device": info.st_dev,
                        "inode": info.st_ino,
                        "inventory": fingerprint,
                    },
                )
                directory = backend = None
                if mapped is None:
                    directory = AccountDirectory(inventory.account_directory_file)
                    backend = (
                        self.backend if self.backend is not None else LocalLaneBackend(inventory)
                    )
                if self._standby is not None:
                    if mapped is not None and (
                        mapped.existing is not None or mapped.reserved_subjects()
                    ):
                        raise ValueError("standby slots require a fresh managed-only deployment")
                    authority = mapped.directory if mapped is not None else directory
                    assert authority is not None
                    self._standby.next_check = 0.0
                    first = authority.standby_slot()
                    if first is not None and first[1] == "prepared":
                        authority.withdraw_slot_offer(first[0])
                    if serve:
                        session_cleanup.callback(self._standby.revoke, authority)
                previous = result = None
                accounts_parent = inventory.account_directory_file.parent
                while not stop.is_set():
                    before = _directory_stamp(accounts_parent) if serve else None
                    if mapped is None:
                        assert directory is not None and backend is not None
                        result = self._pass(inventory, directory, backend, stop)
                    else:
                        result = self._mapped_pass(inventory, mapped, fingerprint, stop)
                    if result != previous:
                        report(result)
                        previous = result
                    if not serve or stop.is_set():
                        break
                    if result.status != "initialization_pending" and _wait_for_account_change(
                        stop, accounts_parent, before
                    ):
                        break
                if result is None or (stop.is_set() and result.status != "stopped"):
                    result = Report("stopped")
                    report(result)
                return result
        report(result)
        return result

    def _reconcile(
        self, inventory, directory, backend, stop: Event, *, layout=None, check_view=None
    ):
        slot = None
        problem = False
        if self._standby is not None:
            try:
                slot = self._standby.reserve(inventory, directory, stop)
            except Exception:
                problem = True
        provision = reconcile_once(
            self.config,
            _Pending(
                directory,
                self._pending,
                self.mapped.reserved_subjects() if self.mapped is not None else frozenset(),
            ),
            backend,
            stopping=stop.is_set,
            layout=layout,
        )
        for subject, result in provision.items():
            self._pending.pop(subject, None)
            if result == "unknown":
                try:
                    # Report a blocked request rather than silently spinning.
                    # CAS never overwrites a ready or inactive account.
                    if check_view is not None:
                        if stop.is_set():
                            raise Stopped
                        check_view()
                        if directory.runtime_status(subject) != ("active", "pending"):
                            continue
                        # The mapped writer may still be completing a publication.
                        # Do not race it with a host-side failure CAS.
                        path = inventory.managed_runtime_resources_directory / subject
                        require_private_settings_root(path)
                        try:
                            (path / "publication-attempt.json").lstat()
                        except FileNotFoundError:
                            pass
                        else:
                            raise UnknownOutcome("mapped publication in doubt")
                    directory.finish_initialization(subject, ready=False)
                except Exception:
                    self._pending[subject] = (result, float("inf"))
            elif result == "retry":
                self._pending[subject] = (result, monotonic() + _RETRY)
        state = None
        if self._standby is not None and not problem:
            try:
                state = self._standby.renew(
                    inventory, directory, backend, slot, stop, layout=layout
                )
            except Exception:
                problem = True
        result = {**{s: r for s, (r, _) in self._pending.items()}, **provision}
        if problem:
            result["__standby__"] = "unavailable"
        elif state is not None:
            result["__standby__"] = state
        return provision, result

    def _pass(self, inventory, directory, backend, stop: Event) -> Report:
        provision, provisioning = self._reconcile(inventory, directory, backend, stop)
        if stop.is_set():
            return Report("stopped", provisioning)
        # One credential-free lifecycle snapshot, including ready subjects with
        # missing roots. Do not use the snapshot as a grant or hold this lock
        # while probing any filesystem, database, broker or worker.
        accounts = [Lifecycle(*row) for row in directory.runtime_snapshot()]
        active, provisioning = self._lifecycle(accounts, provision, provisioning)
        root = inventory.managed_runtime_resources_directory
        roots = list(islice(root.iterdir(), inventory.max_lanes + 1))
        if len(roots) > inventory.max_lanes:
            raise ValueError("managed lane capacity exceeded")
        kinds: dict[str, str] = {}
        work: dict[str, _Work] = {}
        counts: Counter[str | int] = Counter([int(inventory.public_origin.rsplit(":", 1)[1])])
        for subject in sorted(active):
            try:
                if not _SUBJECT.fullmatch(subject):
                    raise UnknownOutcome("invalid managed subject")
                path = root / subject
                require_private_settings_root(path)
                plan = Plan.model_validate(_document(path / "plan.json"))
                if plan.subject != subject or plan.fingerprint != inventory.fingerprint():
                    raise UnknownOutcome("managed plan mismatch")
                entry = _work(inventory, Lane(plan, path))
                counts.update(entry.keys)
                work[subject] = entry
            except Exception:
                kinds[subject] = "unverified"
        for subject in self._verified.keys() - work.keys():
            del self._verified[subject]
        for subject in self._retry.keys() - active:
            del self._retry[subject]
        ready = {}
        for subject, entry in work.items():
            if stop.is_set():
                return Report("stopped", provisioning, kinds)
            if any(counts[key] != 1 for key in entry.keys):
                kinds[subject] = "conflict"
                self._verified.pop(subject, None)
                continue
            previous = self._verified.get(subject)
            now = monotonic()
            if previous is None or previous[0] != entry or previous[1] <= now:
                self._verified.pop(subject, None)
                failure, retry = self._retry.get(subject, ("retry", 0.0))
                if retry > now:
                    kinds[subject] = failure
                    continue

                def check(subject: str = subject) -> None:
                    if stop.is_set() or directory.runtime_status(subject) != _READY:
                        raise Stopped

                try:
                    proof = backend.resume(entry.lane, check)
                    check()
                    if (
                        proof.storage_token != entry.tokens[0]
                        or _receipt_stats(entry.lane) != entry.receipt_stats
                    ):
                        raise UnknownOutcome("verified prerequisite binding changed")
                except Stopped:
                    kinds[subject] = "stopped"
                    continue
                except Exception as exc:
                    failure = "unverified" if isinstance(exc, UnknownOutcome) else "retry"
                    kinds[subject] = failure
                    self._retry[subject] = (failure, monotonic() + _RETRY)
                    continue
                self._retry.pop(subject, None)
                self._verified[subject] = (entry, monotonic() + _REVERIFY)
            kinds[subject] = "verified"
            ready[subject] = entry
        recording, extraction = self._dispatch(inventory, directory, ready, stop)
        if recording.lane is not None and recording.status not in _RECORDING_OK | {
            "slot_held",
            "stopped",
        }:
            self._verified.pop(recording.lane, None)
        for subject, result in extraction.items():
            if result == "unavailable":
                self._verified.pop(subject, None)
        report = self._report(provisioning, kinds, recording, extraction, stop)
        return self._attribution_pass(
            report, {s: w.lane for s, w in ready.items()}, directory, stop
        )

    def _lifecycle(self, accounts, provision, provisioning):
        active = {a.subject for a in accounts if (a.state, a.initialization) == _READY}
        pending = {
            a.subject for a in accounts if (a.state, a.initialization) == ("active", "pending")
        }
        self._pending = {s: val for s, val in self._pending.items() if s in pending}
        return active, {
            s: val
            for s, val in provisioning.items()
            if s in provision or s in pending or s == "__standby__"
        }

    def _attribution_pass(
        self, report, lanes, directory, stop, *, check_view=lambda: None, due=lambda: False
    ):
        # Trusted serial supervisor only. Never use a retained subject's binding,
        # a native-adapter credential, or a lane lacking the fresh split receipt.
        options = self.config.fresh_attribution
        if options is None:
            return report
        modules = dict(report.modules)
        degraded = False
        for physical, lane in lanes.items():
            if stop.is_set() or due():
                break
            if lane.plan.fresh_attribution is None:
                continue
            try:
                check_view()
                logical = physical
                if physical.startswith("earslot_"):
                    logical = directory.slot_bindings().get(physical)
                    if logical is None:
                        continue  # prepared but not assigned to a real account

                def eligible(logical=logical, physical=physical, lane=lane):
                    check_view()
                    return (
                        not stop.is_set()
                        and directory.runtime_status(logical) == _READY
                        and directory.runtime_status(physical) == _READY
                        and (
                            physical == logical
                            or directory.slot_bindings().get(physical) == logical
                        )
                        and Plan.model_validate(_document(lane.root / "plan.json")) == lane.plan
                    )

                if not eligible():
                    continue
                if options != lane.plan.fresh_attribution:
                    raise UnknownOutcome("attribution profile differs; explicit handoff required")
                for owner in _OWNERS:
                    if stop.is_set() or due() or not eligible():
                        break
                    # Re-check the per-principal receipt against the pinned state identity.
                    try:
                        credential = _document(lane.root / "identities" / (owner + ".json"))
                        cfg = _attribution_files(lane, owner, {owner: credential}, prepare=False)
                        ran = mvp_worker.run_attribution_tick(cfg, stop, admit=eligible)
                        status = "tick" if ran else "not_admitted"
                    except Exception:
                        # A per-domain transport or journal failure is not authority
                        # to write as another worker, nor to discard pending events.
                        status = "unavailable"
                        degraded = True
                    modules.setdefault(logical, {})[owner] = {"tick": status}
            except Exception:
                degraded = True
                modules.setdefault(physical, {})["attribution_dispatch"] = {"tick": "unavailable"}
        return replace(
            report,
            modules=modules,
            status="degraded" if degraded and report.status == "done" else report.status,
        )

    @staticmethod
    def _report(provisioning, kinds, recording, extraction, stop: Event) -> Report:
        status = "done"
        if stop.is_set():
            status = "stopped"
        elif (
            recording.status not in _RECORDING_OK
            or "unavailable" in extraction.values()
            or any(v != "verified" for v in kinds.values())
            or any(v in {"retry", "unknown"} for v in provisioning.values())
        ):
            status = "degraded"
        # Do not put the recording slot's resolution token in the service log.
        return Report(status, provisioning, kinds, recording.status, recording.lane, extraction)

    def _mapped_pass(
        self, inventory: HostInventory, mapped: MappedRuntime, fingerprint: str, stop: Event
    ) -> Report:
        def check_view() -> None:
            mapped.check_launches(inventory)
            if _mapped_fingerprint(inventory, mapped.layout.resource_root) != fingerprint:
                raise ValueError("mapped runtime roots changed")

        directory = mapped.directory
        wake = (
            _InitializationWake(
                inventory.account_directory_file.parent,
                lambda: bool(
                    _Pending(
                        directory, self._pending, mapped.reserved_subjects()
                    ).pending_initializations()
                ),
            )
            if self._resident
            else None
        )

        def due() -> bool:
            return wake is not None and not stop.is_set() and wake.due()

        check_view()
        provision, provisioning = self._reconcile(
            inventory, directory, mapped.backend, stop, layout=mapped.layout, check_view=check_view
        )
        if stop.is_set():
            return Report("stopped", provisioning)
        check_view()
        snapshot = directory.snapshot()
        active, provisioning = self._lifecycle(snapshot, provision, provisioning)
        existing = mapped.existing
        existing_subjects = mapped.reserved_subjects()
        # Unproven existing households remain visible blockers, never fresh requests.
        active.update(
            row.subject
            for row in snapshot
            if row.state == "active" and row.subject in existing_subjects
        )
        active.update(existing_subjects - {row.subject for row in snapshot})
        root = inventory.managed_runtime_resources_directory
        if len(list(islice(root.iterdir(), inventory.max_lanes + 1))) > inventory.max_lanes:
            raise ValueError("managed lane capacity exceeded")

        def eligible(subject: str) -> bool:
            return not stop.is_set() and directory.runtime_status(subject) == _READY

        def keys(plan: Plan):
            return (
                endpoint(plan.storage_url),
                endpoint(plan.gateway_url),
                ("localhost", plan.nats_port),
                plan.claim,
                plan.storage_port,
                plan.gateway_port,
                plan.nats_port,
                plan.binding_token,
                plan.pg_password,
                plan.nats_token,
            )

        lanes: dict[str, Lane] = {}
        kinds: dict[str, str] = {}
        counts: Counter[object] = Counter(
            [
                int(inventory.public_origin.rsplit(":", 1)[1]),
                endpoint(inventory.public_origin),
            ]
        )
        retained: dict[str, ExistingBinding] = {}
        if existing is not None:
            try:
                retained = existing.accounts.load()
            except Exception:
                retained = {}  # Missing evidence stays UNKNOWN; never fall back to Plan.
        for binding in retained.values():
            counts.update(binding.endpoints)  # Also reserve disabled households' endpoints.
        for subject in sorted(active):
            if subject in existing_subjects:
                kinds[subject] = "unverified"
                continue
            try:
                path = root / subject  # ManagedDirectoryClient validates every subject.
                require_private_settings_root(path)
                plan = Plan.model_validate(_document(path / "plan.json"))
                if plan.subject != subject or plan.fingerprint != fingerprint:
                    raise UnknownOutcome("mapped lane plan mismatch")
                lane = Lane(plan, path)
                _require_control_lane(lane)
                counts.update(keys(plan))
                lanes[subject] = lane
            except Exception:
                kinds[subject] = "unverified"
        work: dict[str, MappedWork] = {}
        verifying = True
        for subject, lane in lanes.items():
            if due():
                return Report("initialization_pending", provisioning)
            if any(counts[key] != 1 for key in keys(lane.plan)):
                kinds[subject] = "conflict"
                continue

            def check(subject: str = subject) -> None:
                if (verifying and due()) or not eligible(subject):
                    raise Stopped

            try:
                check()
                mapped.layout.verify(lane.plan)
                check()
                launch = mapped.backend.verify_ready(lane, check)
                check()
                if not isinstance(launch, MappedWork):
                    raise ValueError("missing mapped lane launch binding")
            except Stopped:
                kinds[subject] = "stopped"
            except Exception:
                kinds[subject] = "unverified"
            else:
                kinds[subject] = "verified"
                work[subject] = launch

        if existing is not None:
            for subject in sorted(active & existing_subjects):
                if due():
                    return Report("initialization_pending", provisioning)
                binding = retained.get(subject)
                if binding is None:
                    continue
                if any(counts[listener] != 1 for listener in binding.endpoints):
                    kinds[subject] = "conflict"
                    continue

                def check(subject: str = subject) -> None:
                    if verifying and due():
                        raise Stopped
                    check_view()
                    if not eligible(subject):
                        raise Stopped
                    # Existing is not allowed to acquire a fresh plan or descriptor.
                    for path in (
                        root / subject,
                        inventory.managed_runtime_directory / (subject + ".json"),
                    ):
                        try:
                            path.lstat()
                        except FileNotFoundError:
                            continue
                        raise UnknownOutcome("ambiguous existing/fresh binding")

                try:
                    work[subject] = existing.resolve(binding, check)
                except Stopped:
                    kinds[subject] = "stopped"
                except Exception:
                    kinds[subject] = "unverified"
                else:
                    kinds[subject] = "verified"

        # Some bound launchers retain their check closure. Never interrupt an
        # admitted recording/extraction or leave its FairSlot claim uncertain.
        verifying = False
        if due():
            return Report("initialization_pending", provisioning)
        recording = self._mapped_recording(
            active,
            work,
            eligible,
            check_view,
            stop,
            is_active=lambda subject: directory.runtime_status(subject)[0] == "active",
            yield_before_claim=due,
        )
        if recording.status == "initialization_pending":
            return Report("initialization_pending", provisioning, kinds, recording.status)
        extraction = {}
        for subject, entry in work.items():
            if stop.is_set() or due():
                break
            try:
                check_view()
                if not eligible(subject):
                    extraction[subject] = "not_admitted"
                    continue

                def permit(subject: str = subject) -> bool:
                    try:
                        check_view()
                        return eligible(subject)
                    except Exception:
                        return False

                ticked = entry.extraction_tick(stop, permit)
                if type(ticked) is not bool:
                    raise ValueError("invalid mapped extraction result")
                extraction[subject] = "tick" if ticked else "not_admitted"
            except Exception:
                extraction[subject] = "unavailable"
        # This is the existing serial owner loop, after lifecycle and per-lane
        # verification. Unknown module outcomes have a separate durable fence;
        # extensions have no access to the recording/GPU slot or host commands.
        modules = {s: dict(w.modules) for s, w in work.items() if w.modules}
        # Core workers consume the immutable physical config/UDS and policy file.
        # Grant selection and external module queues are keyed by the logical user.
        aliases = (
            directory.slot_bindings()
            if self.config.module_extensions
            and any(re.fullmatch(r"earslot_[a-f0-9]{24}", p) for p in work)
            else {}
        )
        logical_work = {aliases.get(p, p): value for p, value in work.items()}
        if len(logical_work) != len(work):
            raise UnknownOutcome("slot binding conflict")
        physical = {aliases.get(p, p): p for p in work}
        for binding in self._extension_bindings(logical_work):
            if stop.is_set() or due():
                break
            subject = binding.subject

            def module_eligible(subject: str = subject) -> bool:
                check_view()
                return eligible(physical[subject])

            owner_root = inventory.managed_runtime_resources_directory.parent
            state = managed_module_tick.dispatch(
                owner_root, binding, inventory.public_origin, module_eligible
            )
            modules.setdefault(subject, {})[binding.module_id] = {"tick": state}
        result = self._report(provisioning, kinds, recording, extraction, stop)
        report = Report(
            "initialization_pending" if due() and result.status == "done" else result.status,
            result.provisioning,
            result.prerequisites,
            result.recording,
            result.recording_lane,
            result.extraction,
            modules,
        )
        return self._attribution_pass(
            report,
            {s: lane for s, lane in lanes.items() if s in work},
            directory,
            stop,
            check_view=check_view,
            due=due,
        )

    def _mapped_recording(
        self,
        active: set[str],
        work: dict[str, MappedWork],
        eligible: Callable[[str], bool],
        check_view: Callable[[], None],
        stop: Event,
        *,
        is_active: Callable[[str], bool] | None = None,
        yield_before_claim: Callable[[], bool] | None = None,
    ) -> recording_slot.Result:
        postponed = False

        def probe(subject: str) -> Snapshot:
            if not eligible(subject):
                return Snapshot(
                    Readiness.UNKNOWN
                    if is_active is not None and is_active(subject)
                    else Readiness.DISABLED
                )
            entry = work.get(subject)
            return Snapshot(Readiness.UNKNOWN if entry is None else entry.recording_probe())

        def launch(subject: str) -> str:
            def permit() -> bool:
                try:
                    check_view()
                    for sibling in sorted(active - {subject}):
                        if probe(sibling).readiness is Readiness.UNKNOWN:
                            return False
                    return (
                        probe(subject).readiness is Readiness.READY
                        and eligible(subject)
                        and not stop.is_set()
                    )
                except Exception:
                    return False

            return mapped_recording.call_lane(work[subject].recording_argv, permit=permit)

        def selection(subject: str) -> Snapshot:
            # FairSlot scans every binding in strict mode BEFORE writing a claim.
            # Never use this yield in permit() after a lease has been issued.
            nonlocal postponed
            if yield_before_claim is not None and yield_before_claim():
                postponed = True
                return Snapshot(Readiness.UNKNOWN)
            snapshot = probe(subject)
            if yield_before_claim is not None and yield_before_claim():
                postponed = True
                return Snapshot(Readiness.UNKNOWN)
            return snapshot

        def bind(subject: str) -> Binding:
            return Binding(subject, lambda: selection(subject), lambda _: launch(subject))

        if stop.is_set():
            return recording_slot.Result("stopped")
        try:
            check_view()
            slot = FairSlot(self.slot_directory, map(bind, active))
            with slot.acquire(freeze_on_unknown=True) as lease:
                if stop.is_set():
                    return recording_slot.Result("stopped")
                if lease is None:
                    return recording_slot.Result("no_enabled_lane")
                try:
                    returned = lease.run()
                    status = returned if isinstance(returned, str) else "unknown"
                except Exception:
                    status = "unknown"
                if status in {"unknown", "commit_unknown"}:
                    lease.hold()
                return recording_slot.Result(status, lease.claim.lane)
        except SlotBusy:
            return recording_slot.Result("slot_busy")
        except SlotHeld as held:
            return recording_slot.Result("slot_held", held.claim.lane)
        except ReadinessUnknown as failed:
            if postponed:
                return recording_slot.Result("initialization_pending")
            return recording_slot.Result("refresh_unavailable", failed.lane)
        except Exception:
            return recording_slot.Result("unavailable")

    def _dispatch(self, inventory, directory, ready, stop: Event):
        def bound(subject, projection, native):
            entry = ready[subject]
            fixed = inventory.recording
            if (
                projection._policy_root != inventory.policy_root
                or projection._commands
                or native.storage_url != entry.lane.plan.storage_url
                or native.storage_token != entry.tokens[1]
                or native.version != fixed.adapter_version
                or native.command != fixed.launcher_argv
                or native.ffmpeg != fixed.ffmpeg_path
                or native.ffprobe != fixed.ffprobe_path
                or native.offline_sockets is not None
            ):
                raise UnknownOutcome("managed recording binding mismatch")

        try:
            recording = recording_slot.dispatch(
                inventory.managed_runtime_resources_directory,
                stopping=stop.is_set,
                candidates=tuple(ready),
                slot_directory=self.slot_directory,
                admission=directory.runtime_admission,
                validate_lane=bound,
            )
        except Exception:
            recording = recording_slot.Result("unavailable")
        extraction = {}
        for subject, entry in ready.items():
            if stop.is_set():
                break

            def admit(subject: str = subject) -> bool:
                with directory.runtime_admission(subject) as allowed:
                    return allowed and not stop.is_set()

            try:
                ticked = mvp_worker.run_extraction_tick(entry.config, stop, admit=admit)
                extraction[subject] = "tick" if ticked else "not_admitted"
            except Exception:
                extraction[subject] = "unavailable"
        return recording, extraction


def _emit(report: Report) -> None:
    print(json.dumps(asdict(report), sort_keys=True), flush=True)


def main(argv: list[str] | None = None, *, mapped: MappedRuntime | None = None) -> int:
    parser = mvp_worker.Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--slot-directory", type=Path, required=True)
    parser.add_argument("--mapped", action="store_true", help="require a trusted local assembly")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--once", action="store_true")
    action.add_argument("--serve", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        if args.mapped != (mapped is not None):
            raise ValueError("mapped mode requires explicit opt-in and a trusted assembly")
        stop = Event()
        with mvp_worker.stopping(stop):
            config = HostConfig.model_validate(_document(args.config))
            if config.enabled:
                # Do not let libpq select host-supplied defaults beyond inventory.
                for name in tuple(os.environ):
                    if name.startswith("PG"):
                        del os.environ[name]
            result = Runtime(config, args.slot_directory, mapped=mapped).run(
                serve=args.serve, stop=stop, report=_emit
            )
    except (OwnerBusy, SlotBusy):
        _emit(Report("owner_busy"))
        return 1
    except Exception:
        _emit(Report("unavailable"))
        return 1
    finally:
        logging.disable(previous)
    return 0 if result.status in {"disabled", "done", "stopped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
