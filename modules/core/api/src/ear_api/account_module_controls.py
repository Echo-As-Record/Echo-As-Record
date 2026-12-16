"""Opt-in production preferences and shared policy; this API never starts workers."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.application_policy import ACTIVITY_APP, ACTIVITY_TOOL, OFFICIAL_APPLICATIONS
from ear_api.builtins import provider
from ear_api.manual_receipts import (
    MAX_MANUAL_TICKETS,
    MAX_RETIRED_IDS,
    ManualReceipts,
    ReceiptInterval,
    Ticket,
    fingerprint,
)
from ear_api.models import MAX_REVISION, decode_json_object, load_json_object
from ear_api.module_manifests import ControlField, InstalledCatalog
from ear_api.module_settings import SettingValue
from ear_api.module_web_paths import RETIRED_MODULES
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

MODULE_CONTROLS = "/v1/settings/module-controls"
# Fixed production allowlist: a manifest alone never grants control or admission.
STOCK_MODULES = (
    frozenset(
        {
            "location_upload",
            "raw_materials",
            "recording_upload",
        }
    )
    | OFFICIAL_APPLICATIONS
)
# Keep inactive revisions in the stock file across unrelated settings updates.
_STORED_MODULES = STOCK_MODULES | RETIRED_MODULES
# Allow even 512-character strings that each require six bytes per JSON escape.
_LIMIT = 512 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class ModulePreference(_Strict):
    enabled: bool
    expected_revision: int = Field(ge=1, le=MAX_REVISION)
    values: dict[str, SettingValue] = Field(default_factory=dict, max_length=16, repr=False)


class _Entry(_Strict):
    enabled: bool
    revision: int = Field(ge=1, le=MAX_REVISION)
    values: dict[str, SettingValue] = Field(default_factory=dict, max_length=16, repr=False)


class _State(_Strict):
    version: Literal[1]
    modules: dict[str, _Entry] = Field(max_length=256)


class _File(_State):
    version: Literal[1]
    modules: dict[str, _Entry] = Field(max_length=len(_STORED_MODULES))

    @model_validator(mode="after")
    def known_modules(self) -> Self:
        if self.modules.keys() - _STORED_MODULES:
            raise ValueError("unknown production module")
        return self


@dataclass(frozen=True)
class PolicySnapshot:
    global_policy: _State
    account: _State | None
    allowed: frozenset[str] = STOCK_MODULES
    dependencies: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    global_conflicts: frozenset[str] = frozenset()
    account_conflicts: frozenset[str] = frozenset()
    site_disabled: frozenset[str] = frozenset()

    def repair_needed(self, module: str) -> bool:
        return module in (self.global_conflicts if self.account is None else self.account_conflicts)

    def conflicted(self, module: str) -> bool:
        return module in self.global_conflicts or module in self.account_conflicts

    def switch_owner(self, module: str) -> str:
        if module == ACTIVITY_TOOL and ACTIVITY_APP in self.allowed:
            return ACTIVITY_APP
        return module

    def stored(self, module: str, *, operator: bool) -> _Entry:
        state = self.global_policy if operator else self.account
        assert state is not None
        return state.modules.get(module, _Entry(enabled=operator, revision=1))

    def _effective_entry(self, module: str, *, operator: bool) -> _Entry:
        entry = self.stored(module, operator=operator)
        owner = self.switch_owner(module)
        if owner == module:
            return entry
        parent = self.stored(owner, operator=operator)
        # Either change invalidates a previously selected or confirmed interval.
        revision = entry.revision + parent.revision - 1
        if revision > MAX_REVISION:
            raise GatewayError(409, "module_revision_exhausted")
        return _Entry(enabled=parent.enabled, revision=revision, values=entry.values)

    def saved(self, module: str) -> _Entry:
        return self._effective_entry(module, operator=self.account is None)

    def global_saved(self, module: str) -> _Entry:
        return self._effective_entry(module, operator=True)

    def own_enabled(self, module: str) -> bool:
        return (
            module in self.allowed
            and module not in self.site_disabled
            and self.switch_owner(module) not in self.site_disabled
            and not self.conflicted(module)
            and not self.conflicted(self.switch_owner(module))
            and self.global_saved(module).enabled
            and self.saved(module).enabled
        )

    def blockers(self, module: str) -> tuple[str, ...]:
        # Iterative traversal; each reachable dependency examined at most once.
        # Cycles among installed modules are rejected at catalog construction.
        pending = list(self.dependencies.get(module, ()))
        visited: set[str] = set()
        missing: set[str] = set()
        while pending:
            key = pending.pop()
            if key in visited:
                continue
            visited.add(key)
            if not self.own_enabled(key):
                missing.add(key)
            else:
                pending.extend(self.dependencies.get(key, ()))
        return tuple(sorted(missing))

    def enabled(self, module: str) -> bool:
        assert self.account is not None
        return self.own_enabled(module) and not self.blockers(module)


@dataclass(frozen=True, slots=True)
class ScopeSnapshot:
    revision: int
    values: Mapping[str, SettingValue]


@dataclass(frozen=True, slots=True)
class TaskModuleSettings:
    global_settings: ScopeSnapshot
    account_settings: ScopeSnapshot


def _resolved(fields: Mapping[str, ControlField], entry: _Entry) -> ScopeSnapshot:
    values = {key: entry.values.get(key, spec.default) for key, spec in fields.items()}
    return ScopeSnapshot(entry.revision, MappingProxyType(values))


class AccountModuleControls:
    """A shared global ceiling and one lane preference file, bound by trusted assembly."""

    def __init__(
        self,
        root: Path,
        subject: str | None,
        catalog: InstalledCatalog,
        *,
        owner: str | None = None,
        managed_grants: Collection[str] = (),
        claim_modules: Collection[str] = (),
        settings_readers: Collection[str] = (),
    ) -> None:
        if subject is not None and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", subject) is None:
            raise ValueError("invalid module controls lane")
        if owner is not None and (
            subject is None or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", owner)
        ):
            raise ValueError("invalid manual request owner")
        self._subject, self._owner = subject, owner or subject
        self._manual = self._file(root / f"manual.account-{subject}.json") if subject else None
        self._global = self._file(root / "global.json")
        self._account = self._file(root / f"account-{subject}.json") if subject else None
        self._ext_global = self._file(root / "extensions.global.json")
        self._ext_account = (
            self._file(root / f"extensions.account-{subject}.json") if subject else None
        )
        self._catalog = catalog
        declarations = {
            key: item.manifest
            for key, item in catalog.items()
            if (
                (key in STOCK_MODULES or item.trusted_worker or item.trusted_application)
                and not item.external
            )
            or (key in managed_grants and key not in RETIRED_MODULES and item.external)
        }
        self._allowed = frozenset(declarations)
        self._site_disabled = frozenset(k for k in declarations if catalog[k].site_disabled)
        self._settings_readers = self._allowed.intersection(settings_readers)
        self._claim_modules = frozenset(
            k
            for k in claim_modules
            if k in self._allowed
            and catalog[k].external
            and catalog[k].manifest.metadata.category == "preprocessing"
        )
        self._deps = MappingProxyType(
            {k: m.requires for k, m in declarations.items() if m.requires}
        )
        self._read_extensions = bool(self._allowed - STOCK_MODULES)
        self._fields = {
            scope: {
                key: MappingProxyType(
                    {k: f for k, f in manifest.settings.fields.items() if f.scope == scope}
                )
                for key, manifest in declarations.items()
            }
            for scope in ("system", "account")
        }

    def fields(self, module: str, *, operator: bool) -> Mapping[str, ControlField]:
        declarations = self._fields["system" if operator else "account"]
        if module not in declarations:
            raise GatewayError(404, "not_found")
        return declarations[module]

    def task_parameters(self, module: str, snapshot: PolicySnapshot) -> dict:
        """Serialize only the bound module's declared non-secret controls at admission."""
        assert snapshot.account is not None
        scopes = {
            "admin": _resolved(self.fields(module, operator=True), snapshot.global_saved(module)),
            "user": _resolved(self.fields(module, operator=False), snapshot.saved(module)),
        }
        return {
            scope: {"revision": value.revision, "values": dict(value.values)}
            for scope, value in scopes.items()
        }

    def bound_settings(self, module: str, policy: PolicySnapshot) -> TaskModuleSettings:
        return TaskModuleSettings(
            _resolved(self.fields(module, operator=True), policy.global_saved(module)),
            _resolved(self.fields(module, operator=False), policy.saved(module)),
        )

    def bind_for_task(self, module: str) -> Callable[[], TaskModuleSettings | None]:
        """Trusted assembly only: hand out a lane- and module-bound read function.

        Call once before each new task and hold that pair for its lifetime. None
        means the controls' policy is disabled; a pair is not a grant of admission
        or a runtime acknowledgement. Never give workers access to the settings root.
        """
        admin_fields = self.fields(module, operator=True)
        user_fields = self.fields(module, operator=False)

        def read() -> TaskModuleSettings | None:
            snapshot = self.snapshot()
            if not snapshot.enabled(module):
                return None
            return TaskModuleSettings(
                _resolved(admin_fields, snapshot.global_saved(module)),
                _resolved(user_fields, snapshot.saved(module)),
            )

        return read

    def _receipts(self, directory: int) -> ManualReceipts:
        if self._manual is None or self._subject is None or self._owner is None:
            raise GatewayError(403, "account_scope_unavailable")
        raw = self._manual.read(directory)
        if raw is None:
            return ManualReceipts(subject=self._subject, owner=self._owner)
        try:
            ledger = ManualReceipts.model_validate(decode_json_object(raw, max_bytes=_LIMIT))
            if (ledger.subject, ledger.owner) != (self._subject, self._owner):
                raise ValueError("manual receipt owner mismatch")
            return ledger
        except ValueError:
            raise GatewayError(503, "manual_receipt_unavailable") from None

    def _current_ticket(self, module, bound, directory):
        policy = self._snapshot(directory, operator=False)
        if (
            not policy.enabled(module)
            or self._catalog[module].external
            or not self._catalog[module].trusted_worker
        ):
            return None
        current = TaskModuleSettings(
            _resolved(self.fields(module, operator=True), policy.global_saved(module)),
            _resolved(self.fields(module, operator=False), policy.saved(module)),
        )
        if current != bound:
            return None
        sig = fingerprint(
            module,
            bound.global_settings.values,
            bound.account_settings.values,
            activation_id=self._catalog[module].activation_id,
        )
        ledger = self._receipts(directory)
        previous = ledger.modules.get(module)
        generation = (bound.global_settings.revision, bound.account_settings.revision, sig)
        if (
            previous
            and (previous.global_revision, previous.account_revision, previous.fingerprint)
            == generation
        ):
            current_ticket = previous
            prior_confirmed = tuple(ledger.history.get(module, ()))
        else:
            current_ticket = None
            prior_confirmed = ()
        return ledger, current_ticket, prior_confirmed, generation

    @staticmethod
    def _legacy_saved_interval(bound: TaskModuleSettings) -> ReceiptInterval:
        vals = bound.account_settings.values
        start, end = vals.get("window_start"), vals.get("window_end")
        if vals.get("allow_model_calls") is not True or not (
            isinstance(start, str) and isinstance(end, str)
        ):
            raise GatewayError(503, "manual_receipt_unavailable")
        try:
            parsed = ReceiptInterval(start=start, end=end)
        except ValueError:
            raise GatewayError(503, "manual_receipt_unavailable") from None
        lo, hi = parsed.canonical_bounds()
        if hi - lo > timedelta(seconds=24 * 60 * 60):
            raise GatewayError(503, "manual_receipt_unavailable")
        return parsed

    @classmethod
    def _ticket_bounds(
        cls, ticket: Ticket, bound: TaskModuleSettings
    ) -> tuple[ReceiptInterval, tuple[datetime, datetime]]:
        resolved = ticket.interval or cls._legacy_saved_interval(bound)
        return resolved, resolved.canonical_bounds()

    def manual_ticket(self, module: str, bound: TaskModuleSettings) -> Ticket | None:
        if self._manual is None:
            return None
        with self._manual.locked(write=False) as directory:
            current = self._current_ticket(module, bound, directory)
            return current[1] if current else None

    def _supports_manual_extract(self, module: str) -> bool:
        item = self._catalog.get(module)
        return bool(
            item
            and item.trusted_worker
            and item.manifest.bindings
            and any(
                (s.name, s.version) == ("ui.manual_extract", 1)
                for s in item.manifest.bindings.provides
            )
        )

    def confirmed_requests(self, module: str, bound: TaskModuleSettings) -> tuple[str, ...]:
        # Do not inspect a ledger or contact Storage for unrelated modules.
        if self._manual is None or not self._supports_manual_extract(module):
            return ()
        with self._manual.locked(write=False) as directory:
            current = self._current_ticket(module, bound, directory)
            if current is None:
                return ()
            _, latest, prior_confirmed, _ = current
            ids = [t.feedback_id for t in prior_confirmed]
            if latest is not None and latest.state == "confirmed":
                ids.append(latest.feedback_id)
            return tuple(ids)

    def confirmed_request(self, module: str, bound: TaskModuleSettings) -> str | None:
        confirmed = self.confirmed_requests(module, bound)
        return confirmed[-1] if confirmed else None

    def transition_request(
        self,
        module: str,
        bound: TaskModuleSettings,
        *,
        owner: str,
        request_id: str,
        feedback_id: str,
        interval: Mapping[str, str] | ReceiptInterval | None = None,
        exists: bool,
        confirm: bool,
    ) -> Ticket:
        """No Storage I/O under lock. A pre-existing ID without our reservation is not adoptable."""
        journal = self._manual
        if journal is None or owner != self._owner:
            raise GatewayError(403, "forbidden")
        if interval is None:
            vals = bound.account_settings.values
            start, end = vals.get("window_start"), vals.get("window_end")
            if not (isinstance(start, str) and isinstance(end, str)):
                raise GatewayError(422, "invalid_input")
            raw_interval: Mapping[str, str] = {"start": start, "end": end}
        elif isinstance(interval, ReceiptInterval):
            raw_interval = {"start": interval.start, "end": interval.end}
        else:
            raw_interval = interval
        try:
            req_interval = ReceiptInterval.model_validate(dict(raw_interval))
        except ValueError:
            raise GatewayError(422, "invalid_input") from None
        req_bounds = req_interval.canonical_bounds()
        with journal.locked(write=True) as directory:
            current = self._current_ticket(module, bound, directory)
            if current is None:
                raise GatewayError(409, "module_revision_conflict")
            ledger, previous, prior_confirmed, (system, account, sig) = current
            for hist in prior_confirmed:
                _, hist_bounds = self._ticket_bounds(hist, bound)
                if (hist.request_id, hist.feedback_id) == (
                    request_id,
                    feedback_id,
                ) and hist_bounds == req_bounds:
                    if not exists:
                        raise GatewayError(503, "manual_receipt_unavailable")
                    return hist
                if (
                    hist.request_id == request_id
                    or hist.feedback_id == feedback_id
                    or hist_bounds == req_bounds
                ):
                    raise GatewayError(409, "manual_request_conflict")
            next_history = dict(ledger.history)
            next_retired = dict(ledger.retired)
            if previous is not None:
                prev_interval, prev_bounds = self._ticket_bounds(previous, bound)
                if (previous.request_id, previous.feedback_id) == (request_id, feedback_id):
                    if prev_bounds != req_bounds:
                        raise GatewayError(409, "manual_request_conflict")
                    if previous.state == "confirmed":
                        if not exists:
                            raise GatewayError(503, "manual_receipt_unavailable")
                        return previous
                    if not confirm:
                        return previous
                    if not exists:
                        raise GatewayError(503, "manual_receipt_unavailable")
                    ticket = previous.model_copy(
                        update={
                            "state": "confirmed",
                            **({"interval": prev_interval} if previous.interval is None else {}),
                        }
                    )
                else:
                    if (
                        previous.request_id == request_id
                        or previous.feedback_id == feedback_id
                        or previous.state != "confirmed"
                        or prev_bounds == req_bounds
                    ):
                        raise GatewayError(409, "manual_request_conflict")
                    if len(prior_confirmed) + 1 >= MAX_MANUAL_TICKETS:
                        raise GatewayError(409, "manual_request_limit_reached")
                    if confirm or exists:
                        raise GatewayError(409, "manual_request_conflict")
                    archived = (
                        previous
                        if previous.interval is not None
                        else previous.model_copy(update={"interval": prev_interval})
                    )
                    next_history[module] = [*prior_confirmed, archived]
                    ticket = Ticket(
                        state="reserved",
                        request_id=request_id,
                        feedback_id=feedback_id,
                        global_revision=system,
                        account_revision=account,
                        fingerprint=sig,
                        interval=req_interval,
                    )
            else:
                # A lost reply can leave a reservation before Storage receives
                # anything. Do not let the same retry bridge a retired activation.
                retired_tickets = [
                    *ledger.history.get(module, ()),
                    *([old] if (old := ledger.modules.get(module)) is not None else []),
                ]
                retired_ids = list(ledger.retired.get(module, ()))
                for item in retired_tickets:
                    for seen_id in (item.request_id, item.feedback_id):
                        if seen_id not in retired_ids:
                            retired_ids.append(seen_id)
                stale_retry = self._catalog[module].activation_id is not None and (
                    request_id in retired_ids or feedback_id in retired_ids
                )
                if confirm or exists or stale_retry:
                    raise GatewayError(409, "manual_request_conflict")
                next_history.pop(module, None)
                if retired_ids:
                    next_retired[module] = retired_ids[-MAX_RETIRED_IDS:]
                ticket = Ticket(
                    state="reserved",
                    request_id=request_id,
                    feedback_id=feedback_id,
                    global_revision=system,
                    account_revision=account,
                    fingerprint=sig,
                    interval=req_interval,
                )
            next_ledger = ledger.model_copy(
                update={
                    "modules": {**ledger.modules, module: ticket},
                    "history": {k: v for k, v in next_history.items() if v},
                    "retired": {k: v for k, v in next_retired.items() if v},
                }
            )
            journal.write(directory, next_ledger.model_dump_json().encode())
            return ticket

    def global_rows(self) -> list[dict]:
        snapshot = self.snapshot(operator=True)
        return [self.row(key, snapshot) for key in self._catalog if key in self._allowed]

    def row(
        self,
        module_id: str,
        policy: PolicySnapshot,
        *,
        detail: bool = False,
        ready: bool | None = None,
        reason: str | None = None,
    ) -> dict:
        installed = self._catalog.get(module_id)
        if installed is None:
            raise GatewayError(404, "not_found")
        entry = policy.saved(module_id)
        effective = policy.enabled(module_id) if policy.account is not None else None
        return {
            **installed.manifest.presentation(),
            "id": module_id,
            "category": installed.manifest.metadata.category,
            "enabled": entry.enabled,
            **(
                {"switch_owner": policy.switch_owner(module_id)}
                if policy.switch_owner(module_id) != module_id
                else {}
            ),
            "revision": entry.revision,
            "effective_enabled": effective,
            **({"site_disabled": True} if installed.site_disabled else {}),
            "ready": ready,
            "readiness": reason,
            **(
                {"unavailable_dependencies": list(policy.blockers(module_id))}
                if installed.external and policy.account is not None
                else {}
            ),
            **(
                {
                    "parameter_repair_required": policy.repair_needed(module_id),
                    "global_parameter_conflict": module_id in policy.global_conflicts,
                }
                if installed.external
                else {}
            ),
            "has_fields": bool(self.fields(module_id, operator=policy.account is None)),
            "has_system_fields": installed.has_system_fields,
            **(self.details(module_id, policy) if detail else {}),
        }

    def details(self, module: str, snapshot: PolicySnapshot) -> dict:
        fields = self.fields(module, operator=snapshot.account is None)
        return {
            "fields": {
                key: spec.model_dump(mode="json", exclude_none=True, exclude={"scope"})
                for key, spec in fields.items()
            },
            # For repair show a valid proposed replacement, never pass incompatible
            # saved values as if they had been applied. The CAS revision remains intact.
            "values": {key: spec.default for key, spec in fields.items()}
            if snapshot.repair_needed(module)
            else dict(_resolved(fields, snapshot.saved(module)).values),
            "effective_revision": None,
            "apply_status": "not_applicable"
            if not fields
            else "scheduled_placement"
            if not self._catalog[module].external
            and getattr(provider(module), "APPLY_STATUS", None) == "scheduled_placement"
            else "provided_on_claim"
            if module in self._claim_modules
            else "bound_module_read"
            if module in self._settings_readers
            else "host_not_wired",
            "restart_required": any(spec.apply == "restart" for spec in fields.values()),
        }

    @staticmethod
    def _file(path: Path) -> PrivateSettingsFile:
        return PrivateSettingsFile(
            path, _LIMIT, "module_settings_unavailable", trusted_parents=True
        )

    def _read(
        self,
        file: PrivateSettingsFile,
        directory: int,
        *,
        operator: bool,
        conflicts: set[str] | None = None,
    ) -> _State:
        external = conflicts is not None
        raw = file.read(directory)
        if raw is None:
            return _File(version=1, modules={})
        try:
            # External IDs are operator-provisioned map keys, not request authority or CAS fields.
            state = (
                _State.model_validate(decode_json_object(raw, max_bytes=_LIMIT))
                if external
                else _File.model_validate(load_json_object(raw, max_bytes=_LIMIT))
            )
            declarations = self._fields["system" if operator else "account"]
            for module, entry in state.modules.items():
                if external and (
                    module in _STORED_MODULES
                    or re.fullmatch(r"[a-z][a-z0-9_]{0,54}", module) is None
                ):
                    raise ValueError("invalid stored extension id")
                if module not in declarations:
                    # Uninstalled packages retain their CAS state but cannot grant anything.
                    # Validate values against the installed schema on reinstallation.
                    continue
                fields = declarations.get(module, {})
                try:
                    if entry.values.keys() - fields.keys():
                        raise ValueError("unexpected stored keys")
                    for key, value in entry.values.items():
                        fields[key].validate_value(value)
                except ValueError:
                    if conflicts is None:
                        raise  # stock state corruption is not an extension schema migration
                    # Structurally valid old entry that no longer matches the installed
                    # module. Preserve it and its revision; only this module is quarantined.
                    conflicts.add(module)
            return state
        except ValueError:
            raise GatewayError(503, "module_settings_unavailable") from None

    def _snapshot(self, directory: int, *, operator: bool) -> PolicySnapshot:
        global_conflicts: set[str] = set()
        account_conflicts: set[str] = set()

        def state(operator: bool) -> _State:
            file = self._global if operator else self._account
            if file is None:
                raise GatewayError(403, "account_scope_unavailable")
            stock = self._read(file, directory, operator=operator)
            if not self._read_extensions:
                return stock
            extra_file = self._ext_global if operator else self._ext_account
            assert extra_file is not None
            extra = self._read(
                extra_file,
                directory,
                operator=operator,
                conflicts=global_conflicts if operator else account_conflicts,
            )
            return _State.model_construct(version=1, modules={**stock.modules, **extra.modules})

        global_state = state(True)
        account_state = None if operator else state(False)
        return PolicySnapshot(
            global_state,
            account_state,
            self._allowed,
            self._deps,
            frozenset(global_conflicts),
            frozenset(account_conflicts),
            self._site_disabled,
        )

    @contextmanager
    def admission(self) -> Iterator[PolicySnapshot]:
        """Keep short local queue operations serialized with policy changes (never model work)."""
        with self._global.locked(write=False) as directory:
            yield self._snapshot(directory, operator=False)

    def snapshot(self, *, operator: bool = False) -> PolicySnapshot:
        # Both reads use the same directory descriptor and cannot straddle a writer.
        with self._global.locked(write=False) as directory:
            return self._snapshot(directory, operator=operator)

    def update(self, module: str, desired: ModulePreference, *, operator: bool) -> PolicySnapshot:
        fields = self.fields(module, operator=operator)
        with self._global.locked(write=True) as directory:
            snapshot = self._snapshot(directory, operator=operator)
            current = snapshot.saved(module)
            if current.revision != desired.expected_revision:
                raise GatewayError(409, "module_revision_conflict")
            inherited = snapshot.switch_owner(module) != module
            if inherited and current.enabled != desired.enabled:
                raise GatewayError(409, "module_switch_inherited")
            stored = snapshot.stored(module, operator=operator)
            values = stored.values
            values_changed = False
            if "values" in desired.model_fields_set:
                if desired.values.keys() != fields.keys():
                    raise ValueError("exact declared control keys required")
                for key, spec in fields.items():
                    spec.validate_value(desired.values[key])
                if (
                    snapshot.repair_needed(module)
                    or desired.values != _resolved(fields, current).values
                ):
                    values = desired.values
                    values_changed = True
            if current.enabled == desired.enabled and not values_changed:
                return snapshot
            if current.revision == MAX_REVISION:
                raise GatewayError(409, "module_revision_exhausted")
            state = snapshot.global_policy if snapshot.account is None else snapshot.account
            if (
                module == ACTIVITY_APP
                and ACTIVITY_TOOL in self._allowed
                and snapshot.saved(ACTIVITY_TOOL).revision == MAX_REVISION
            ):
                raise GatewayError(409, "module_revision_exhausted")
            state.modules[module] = _Entry(
                enabled=stored.enabled if inherited else desired.enabled,
                revision=stored.revision + 1,
                values=values,
            )
            file = self._global if operator else self._account
            external = module not in STOCK_MODULES
            if external:
                file = self._ext_global if operator else self._ext_account
            entries = {
                k: v for k, v in state.modules.items() if (k not in _STORED_MODULES) == external
            }
            stored = _State(version=1, modules=entries)
            assert file is not None
            file.write(directory, stored.model_dump_json(exclude_defaults=True).encode() + b"\n")
            # Re-evaluate quarantined entries under the same directory lock after a repair.
            return (
                self._snapshot(directory, operator=operator)
                if snapshot.repair_needed(module)
                else snapshot
            )
