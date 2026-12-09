"""Opt-in production preferences and shared policy; this API never starts workers."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.builtins import provider
from ear_api.models import MAX_REVISION, decode_json_object, load_json_object
from ear_api.module_manifests import ControlField, InstalledCatalog
from ear_api.module_settings import SettingValue
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

MODULE_CONTROLS = "/v1/settings/module-controls"
# Fixed production allowlist: a manifest alone never grants control or admission.
STOCK_MODULES = frozenset(
    {
        "activity_notes",
        "collect_librechat",
        "legacy_ear",
        "librechat",
        "location_upload",
        "raw_materials",
        "recording_upload",
        "sequential_records",
    }
)
# Eight modules per file, at most 16 bounded scalar fields per module.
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
    modules: dict[str, _Entry] = Field(max_length=len(STOCK_MODULES))

    @model_validator(mode="after")
    def known_modules(self) -> Self:
        if self.modules.keys() - STOCK_MODULES:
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

    def repair_needed(self, module: str) -> bool:
        return module in (self.global_conflicts if self.account is None else self.account_conflicts)

    def conflicted(self, module: str) -> bool:
        return module in self.global_conflicts or module in self.account_conflicts

    def saved(self, module: str) -> _Entry:
        if self.account is None:
            return self.global_saved(module)
        return self.account.modules.get(module, _Entry(enabled=False, revision=1))

    def global_saved(self, module: str) -> _Entry:
        return self.global_policy.modules.get(module, _Entry(enabled=True, revision=1))

    def own_enabled(self, module: str) -> bool:
        return (
            module in self.allowed
            and not self.conflicted(module)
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
        managed_grants: Collection[str] = (),
        claim_modules: Collection[str] = (),
        settings_readers: Collection[str] = (),
        settings_workers: Collection[str] = (),  # v1 keyword alias
    ) -> None:
        if subject is not None and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", subject) is None:
            raise ValueError("invalid module controls lane")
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
            if (key in STOCK_MODULES and not item.external)
            or (key in managed_grants and item.external)
        }
        self._allowed = frozenset(declarations)
        if settings_readers and settings_workers:
            raise ValueError("conflicting module settings readers")
        self._settings_readers = self._allowed.intersection(settings_readers or settings_workers)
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
            "revision": entry.revision,
            "effective_enabled": effective,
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
                    module in STOCK_MODULES or re.fullmatch(r"[a-z][a-z0-9_]{0,54}", module) is None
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
            values = current.values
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
            state.modules[module] = _Entry(
                enabled=desired.enabled, revision=current.revision + 1, values=values
            )
            file = self._global if operator else self._account
            external = module not in STOCK_MODULES
            if external:
                file = self._ext_global if operator else self._ext_account
            entries = {
                k: v for k, v in state.modules.items() if (k not in STOCK_MODULES) == external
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
