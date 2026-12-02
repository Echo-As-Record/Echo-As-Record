#!/usr/bin/env python3
"""Opt-in C32 Linux host service (see provision_handoff.md for inventory).

Install once in the trusted Ear environment. Pre-create a persistent private
sibling slot directory and initialize it exactly once with managed_dispatch.py
--init. Then run this script with --config, --slot-directory and --serve (or
--once for a single pass). No per-account commands. Keep the inventory, slot,
owner lock and lane resources together. Do not run the standalone provisioner,
dispatcher or stock workers on the same inventory while this service owns it.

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
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from itertools import islice
from pathlib import Path
from threading import Event
from time import monotonic

import recording_slot
from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_extraction.orchestration import CONSUMER
from fair_slot import SlotBusy
from managed_dispatch import _RECORDING_OK, _document, _slot, _token, mvp_worker
from provision_accounts import (
    HostConfig,
    HostInventory,
    Lane,
    Plan,
    Stopped,
    UnknownOutcome,
    VerifiedLane,
    _dto,
    reconcile_once,
    write_document,
)
from provision_local import LocalLaneBackend

_READY = ("active", "ready")
_LOCK = "managed-runtime.lock"
_BINDING = "managed-runtime-owner.json"
_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_POLL = 1.0
_RETRY = 30.0
_REVERIFY = 120.0


class OwnerBusy(RuntimeError):
    """Another host service owns this account directory; do not touch the slot."""


@contextmanager
def _owner(inventory: HostInventory) -> Iterator[None]:
    # Scope ownership to the account directory, not to a caller's choice of
    # slot path. This is independent of the resources flock in reconcile_once
    # and of the slot.lock acquired by recording dispatch and recovery tooling.
    account_file = inventory.account_directory_file
    if account_file.name in {_LOCK, _BINDING}:
        raise ValueError("reserved runtime ownership path")
    with _directory(account_file.parent, trusted_parents=True) as parent:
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
        *(f"identities/{role}{tail}.json" for role in _ROLES for tail in ("", ".intent")),
    ):
        info = (root / name).lstat()
        result.append((info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns))
    for name in ("nats/data", "gateway/journal.sqlite3", "spool/intake.sqlite3"):
        info = (root / name).lstat()
        result.append((info.st_dev, info.st_ino, info.st_mode))
    return tuple(result)


_ROLES = ("api_user", "recording", "extraction", "llm_gateway")


def _work(inventory: HostInventory, lane: Lane) -> _Work:
    root, plan = lane.root, lane.plan
    receipts = _receipt_stats(lane)
    tokens = tuple(_token(lane, role) for role in _ROLES)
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

    def __init__(self, directory: AccountDirectory, deferred: dict[str, tuple[str, float]]):
        self.directory = directory
        self.deferred = deferred

    def pending_initializations(self) -> tuple[str, ...]:
        # Reconcile uses a fresh snapshot under its own resources lock.
        now = monotonic()
        return tuple(
            subject
            for subject in self.directory.pending_initializations()
            if subject not in self.deferred or self.deferred[subject][1] <= now
        )

    def runtime_status(self, subject: str) -> tuple[str, str]:
        return self.directory.runtime_status(subject)

    def finish_initialization(self, subject: str, *, ready: bool) -> bool:
        return self.directory.finish_initialization(subject, ready=ready)


class Runtime:
    """Serial host service; its public run() holds the owner lock through drain."""

    def __init__(
        self, config: HostConfig, slot_directory: Path, *, backend: LocalLaneBackend | None = None
    ):
        self.config = config
        self.slot_directory = slot_directory
        self.backend = backend
        self._verified: dict[str, tuple[_Work, float]] = {}
        self._retry: dict[str, tuple[str, float]] = {}
        self._pending: dict[str, tuple[str, float]] = {}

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
            inventory.check_paths()
            with _owner(inventory):
                slot = _slot(inventory, self.slot_directory)
                slot.pending()  # Never auto-initialize/reset a missing or damaged slot.
                info = self.slot_directory.stat()
                write_document(
                    inventory.account_directory_file.parent / _BINDING,
                    {
                        "version": 1,
                        "slot_directory": str(self.slot_directory),
                        "device": info.st_dev,
                        "inode": info.st_ino,
                        "inventory": inventory.fingerprint(),
                    },
                )
                directory = AccountDirectory(inventory.account_directory_file)
                backend = self.backend if self.backend is not None else LocalLaneBackend(inventory)
                previous = result = None
                while not stop.is_set():
                    result = self._pass(inventory, directory, backend, stop)
                    if result != previous:
                        report(result)
                        previous = result
                    if not serve or stop.wait(_POLL):
                        break
                if result is None or (stop.is_set() and result.status != "stopped"):
                    result = Report("stopped")
                    report(result)
                return result
        report(result)
        return result

    def _pass(self, inventory, directory, backend, stop: Event) -> Report:
        provision = reconcile_once(
            self.config,
            _Pending(directory, self._pending),
            backend,
            stopping=stop.is_set,
        )
        for subject, result in provision.items():
            self._pending.pop(subject, None)
            if result == "unknown":
                try:
                    # Report a blocked request rather than silently spinning.
                    # CAS never overwrites a ready or inactive account.
                    directory.finish_initialization(subject, ready=False)
                except Exception:
                    self._pending[subject] = (result, float("inf"))
            elif result == "retry":
                self._pending[subject] = (result, monotonic() + _RETRY)
        provisioning = {**{s: r for s, (r, _) in self._pending.items()}, **provision}
        if stop.is_set():
            return Report("stopped", provisioning)
        # One credential-free lifecycle snapshot, including ready subjects with
        # missing roots. Do not use the snapshot as a grant or hold this lock
        # while probing any filesystem, database, broker or worker.
        with directory._file.locked(write=False) as fd:
            accounts = directory._read(fd).accounts
        active = {a.subject for a in accounts if (a.state, a.initialization) == _READY}
        pending = {
            a.subject for a in accounts if (a.state, a.initialization) == ("active", "pending")
        }
        self._pending = {s: val for s, val in self._pending.items() if s in pending}
        provisioning = {s: val for s, val in provisioning.items() if s in provision or s in pending}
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


def main(argv: list[str] | None = None) -> int:
    parser = mvp_worker.Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--slot-directory", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--once", action="store_true")
    action.add_argument("--serve", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        stop = Event()
        with mvp_worker.stopping(stop):
            config = HostConfig.model_validate(_document(args.config))
            if config.enabled:
                # Do not let libpq select host-supplied defaults beyond inventory.
                for name in tuple(os.environ):
                    if name.startswith("PG"):
                        del os.environ[name]
            result = Runtime(config, args.slot_directory).run(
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
