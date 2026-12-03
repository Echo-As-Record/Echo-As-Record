"""Retained extraction: fixed verified binding -> one synchronous stock tick.

LOCAL ONLY, not a target/mapped attestation or an HTTP/CLI entrypoint. The caller
must supply the authoritative API directory's independently measured identity,
an ExistingAccounts trust root, authoritative module policy, and a fixed live
Gateway owner verifier. That verifier must check the original endpoint's live
exclusive process, journal and profile ownership/recovery in this same local
view; a bearer, /stats response or ResourcePin alone is NOT ownership proof.
No HTTP owner-token fallback, provisioning, rule seeding, state adoption, timer,
launcher, deployment or automatic retry is provided here. Legacy dispatchers
must be withdrawn before this owner runs; local flock is not a distributed lease.

All pins/configs must remain operator-stable during execution (same-UID/root
hostile mutation is not sandboxed). Original config bytes, URLs, consumer, state,
journal namespace, model, rules and scope remain untouched. Stock Settings still
rejects unsupported consumers/profiles rather than silently renaming them.
Schedule is retained as metadata, not activated by this bounded API; queued
scheduled jobs keep stock processing semantics. The bound stock limits apply.

bind_local_tick returns (stop, permit) -> bool for future existing-runtime wiring.
True means a completed pump tick, not business/model success or target readiness.
Every stock admit rechecks host veto, retained evidence, module policy, live owner
and locked lifecycle, in that order; no IO/wait spans the lifecycle lock. Later
veto drains an admitted synchronous phase. False may follow work; unavailable
may mean effects occurred. Neither result authorizes replay or releasing an
unknown-outcome lease. Target selectors/mounts/bundling are deliberately absent;
local proof must NEVER be promoted into target acceptance.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Protocol

from existing_accounts import CatalogBinding, ExistingAccounts, ExistingBinding, _read
from mapped_extraction import _PinnedDirectory, _root_identity, mvp_worker

_ERROR = "existing_extraction_unavailable"


class ExistingExtractionUnavailable(RuntimeError):
    """Closed failure; potentially partial/unknown outcome, never a retry receipt."""


@dataclass(frozen=True)
class LocalGatewayOwner:
    """Trusted local verifier evidence, NOT wire data or target namespace proof.

    owner_id identifies one exclusive live process incarnation. The verifier
    must reject stopped/replaced/ambiguous owners, even at the same endpoint.
    fingerprint binds all retained pins, including Gateway journal and profile.
    """

    binding_fingerprint: str
    owner_id: str


class LocalGatewayOwnerVerifier(Protocol):
    def __call__(self) -> LocalGatewayOwner:
        """Revalidate the fixed owner; raise on unknown, never accept caller tokens."""
        ...


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError(_ERROR)


def _bind_local_tick(
    binding: ExistingBinding,
    *,
    accounts: ExistingAccounts,
    directory: Path,
    directory_identity: tuple[int, int],
    enabled: Callable[[ExistingBinding], bool | None],
    gateway_owner: LocalGatewayOwner,
    verify_gateway_owner: LocalGatewayOwnerVerifier,
) -> Callable[[Event, Callable[[], bool]], bool]:
    # Pydantic frozen models still contain mutable dictionaries. Snapshot those,
    # too: subsequent caller mutation must not change what this closure executes.
    fixed = ExistingBinding.model_validate(binding.model_dump(mode="json"))
    _require(all(fixed.module(name).state == "bound" for name in ("extraction", "gateway")))
    _require(
        type(gateway_owner) is LocalGatewayOwner
        and gateway_owner.binding_fingerprint == CatalogBinding.from_binding(fixed).fingerprint
        and type(gateway_owner.owner_id) is str
        and bool(gateway_owner.owner_id)
    )
    _require(_root_identity(directory.parent) == directory_identity)
    authority = _PinnedDirectory(directory, directory_identity)
    config_pin = fixed.resources["extraction_config"]

    def retained() -> None:
        _require(accounts.load()[fixed.subject] == fixed)
        _require(_root_identity(directory.parent) == directory_identity)

    retained()
    raw = _read(Path(config_pin.path))
    _require(hashlib.sha256(raw).hexdigest() == config_pin.sha256)
    config = mvp_worker.load_config(config_pin.path)
    _require(_read(Path(config_pin.path)) == raw)
    _require(
        config.module == "extraction"
        and config.storage_url == fixed.role_storage_urls["extraction"]
        and config.gateway_url == fixed.gateway_url
        and config.consumer == fixed.consumer
        and config.journal_namespace == fixed.journal_namespace
        and config.state_dir == fixed.resources["extraction_state"].path
    )
    # Full binding verification above checks BOTH pre-existing identity and lock
    # before State() can run. existing_only in stock also removes create fallbacks
    # if either disappears between this check and constructor open/read.
    retained()

    def tick(stop: Event, permit: Callable[[], bool]) -> bool:
        denied = False

        def admit() -> bool:
            nonlocal denied
            if denied or stop.is_set():
                denied = True
                return False
            if permit() is not True or stop.is_set():
                denied = True
                return False
            retained()
            _require(_read(Path(config_pin.path)) == raw)
            # A protected deployment ceiling and account/global policy must both
            # explicitly allow; missing/unknown policy is not a disabled receipt.
            policy = enabled(fixed)
            if fixed.module("extraction").enabled is False or policy is False:
                denied = True
                return False
            _require(fixed.module("extraction").enabled is True and policy is True)
            _require(fixed.module("gateway").enabled is True)
            proof = verify_gateway_owner()
            _require(type(proof) is LocalGatewayOwner and proof == gateway_owner)
            # The owner hook can perform IO. Recheck retained evidence afterward,
            # before the short lifecycle fence; don't read configs under its lock.
            retained()
            with authority.runtime_admission(fixed.subject) as allowed:
                granted = allowed and not stop.is_set()
            denied = not granted
            return granted

        try:
            # Entry preflight runs even though stock checks admission again. No
            # State constructor or client may run before these existing checks.
            if not admit():
                return False
            return mvp_worker.run_existing_extraction_tick(config, stop, admit=admit)
        except Exception:
            pass
        # Do not retain exception text/context containing config or credentials.
        raise ExistingExtractionUnavailable(_ERROR)

    return tick


def bind_local_tick(
    binding: ExistingBinding,
    *,
    accounts: ExistingAccounts,
    directory: Path,
    directory_identity: tuple[int, int],
    enabled: Callable[[ExistingBinding], bool | None],
    gateway_owner: LocalGatewayOwner,
    verify_gateway_owner: LocalGatewayOwnerVerifier,
) -> Callable[[Event, Callable[[], bool]], bool]:
    """Freeze local-only evidence without opening stock clients or creating state.

    directory_identity must come from the authoritative writer's view, not a
    copied accounts file. Hooks are trusted assembly code, never JSON/user input.
    No target-mode flag exists: target acceptance requires separate integration.
    """
    try:
        return _bind_local_tick(
            binding,
            accounts=accounts,
            directory=directory,
            directory_identity=directory_identity,
            enabled=enabled,
            gateway_owner=gateway_owner,
            verify_gateway_owner=verify_gateway_owner,
        )
    except Exception:
        pass
    raise ExistingExtractionUnavailable(_ERROR)
