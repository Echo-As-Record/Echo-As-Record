"""Optional C32 materials bindings for trusted local code, not an HTTP service."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_contracts.source_material import KIND, Material
from ear_ingest.material_http import paired_source
from ear_ingest.pairing import Pairing
from ear_materials import Delivery, Inbox, MaterialUnavailable, Policy, Receipt
from provision_accounts import (
    HostInventory,
    Lane,
    UnknownOutcome,
    child_directory,
    read_document,
    write_document,
)
from starlette.datastructures import Headers

_WORKER = "materials-worker.json"
_RUNTIME = "materials-runtime.json"
_INBOX = "materials"
_PAIRING = "materials-pairing"
_DB = "materials.sqlite3"
_DEVICES = "devices.sqlite3"

Dispatch = Literal["not_admitted", "idle", "busy", "dispatched", "rejected"]


@dataclass(frozen=True, slots=True)
class MaterialScope:
    subject: str
    claim: str


@dataclass(frozen=True, slots=True)
class MaterialWorker:
    """Installed, trusted code registration; never constructed from a request."""

    target: str
    handle: Callable[[MaterialScope, Delivery, BinaryIO], None]

    def __post_init__(self) -> None:
        if not re.fullmatch(KIND, self.target) or not callable(self.handle):
            raise ValueError("invalid material worker registration")


def _worker_binding(lane: Lane) -> dict:
    return {
        "version": 1,
        "subject": lane.plan.subject,
        "claim": lane.plan.claim,
        "inbox_root": str(lane.root / _INBOX),
    }


def _runtime_binding(lane: Lane, policy_file: Path) -> dict:
    return _worker_binding(lane) | {
        "policy_file": str(policy_file),
        "pairing_root": str(lane.root / _PAIRING),
    }


def _matches(actual: dict | None, expected: dict) -> bool:
    return actual == expected and actual is not None and type(actual["version"]) is int


def _check_store(root: Path, name: str, *, create: bool = False) -> None:
    """SQLite reopens by path. Refuse aliases of databases and their sidecars first."""
    require_private_settings_root(root)
    with _directory(root, trusted_parents=True) as fd:
        absent = False
        sidecars = False
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                info = os.stat(name + suffix, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                absent |= not suffix
                continue
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise MaterialUnavailable("unsafe materials store")
            sidecars |= bool(suffix)
        if absent:
            if not create or sidecars:
                raise UnknownOutcome("missing materials store")
            os.close(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd))
            os.fsync(fd)


def provision_materials(lane: Lane, policy_file: Path) -> None:
    """Prepare both stores before publishing the immutable lane-local descriptors."""
    Policy.from_file(policy_file)
    bindings = {
        lane.root / _RUNTIME: _runtime_binding(lane, policy_file),
        lane.root / _WORKER: _worker_binding(lane),
    }
    pinned = False
    for path, expected in bindings.items():
        actual = read_document(path)
        if actual is not None:
            if not _matches(actual, expected):
                raise UnknownOutcome("materials binding differs")
            pinned = True
    for dirname, name, initialize in (
        (_INBOX, _DB, Inbox),
        (_PAIRING, _DEVICES, Pairing),
    ):
        root = lane.root / dirname if pinned else child_directory(lane.root, dirname)
        _check_store(root, name, create=not pinned)
        initialize(root)
    for path, expected in bindings.items():
        write_document(path, expected)


def _check_lane(inventory: HostInventory, lane: Lane) -> None:
    inventory.check_paths()
    if (
        lane.root != inventory.managed_runtime_resources_directory / lane.plan.subject
        or lane.plan.fingerprint != inventory.fingerprint()
        or read_document(lane.root / "plan.json") != lane.plan.model_dump(mode="json")
    ):
        raise MaterialUnavailable("materials lane does not match the installed inventory")


def bind_materials_ingress(
    inventory: HostInventory, lane: Lane
) -> Callable[[Headers, Material, BinaryIO], Receipt] | None:
    """Bind existing paired-source authentication without exposing a public route."""
    policy_file = inventory.materials_policy_file
    if policy_file is None:
        return None

    def check_binding() -> None:
        _check_lane(inventory, lane)
        if not _matches(read_document(lane.root / _RUNTIME), _runtime_binding(lane, policy_file)):
            raise MaterialUnavailable("materials runtime binding unavailable")

    check_binding()
    policy = Policy.from_file(policy_file)
    root, pairing_root = lane.root / _INBOX, lane.root / _PAIRING
    _check_store(root, _DB)
    _check_store(pairing_root, _DEVICES)
    inbox, pairing = Inbox(root), Pairing(pairing_root)
    directory = AccountDirectory(inventory.account_directory_file)

    def accept(headers: Headers, material: Material, stream: BinaryIO) -> Receipt:
        check_binding()
        _check_store(pairing_root, _DEVICES)
        # No shared bearer or account/source selector: just the bound pairing store.
        source = paired_source(headers, pairing, shared_token="")
        _check_store(root, _DB)
        with directory.runtime_admission(lane.plan.subject) as admitted:
            if not admitted:
                raise MaterialUnavailable("materials lane is not admitting work")
        return inbox.accept(source, material, stream, policy)

    return accept


def bind_materials_worker(
    inventory: HostInventory, lane: Lane, registration: MaterialWorker
) -> Callable[[], Dispatch] | None:
    """Bind one registered target. The admitted call may finish after disable."""
    if inventory.materials_policy_file is None:
        return None

    def check_binding() -> None:
        _check_lane(inventory, lane)
        if not _matches(read_document(lane.root / _WORKER), _worker_binding(lane)):
            raise MaterialUnavailable("materials worker binding unavailable")

    check_binding()
    root = lane.root / _INBOX
    _check_store(root, _DB)
    inbox = Inbox(root)
    directory = AccountDirectory(inventory.account_directory_file)
    scope = MaterialScope(lane.plan.subject, lane.plan.claim)

    def handle(job: Delivery, stream: BinaryIO) -> None:
        registration.handle(scope, job, stream)

    def dispatch() -> Dispatch:
        check_binding()
        _check_store(root, _DB)
        with directory.runtime_admission(scope.subject) as admitted:
            if not admitted:
                return "not_admitted"
        return inbox.deliver_once(registration.target, handle)

    return dispatch
