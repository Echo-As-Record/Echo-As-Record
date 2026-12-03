"""Opt-in production preferences and shared policy; this API never starts workers."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.models import MAX_REVISION, load_json_object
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
        "recording_upload",
        "sequential_records",
    }
)
# Seven modules per file, at most 16 bounded scalar fields per module.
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


class _File(_Strict):
    version: Literal[1]
    modules: dict[str, _Entry] = Field(max_length=len(STOCK_MODULES))

    @model_validator(mode="after")
    def known_modules(self) -> Self:
        if self.modules.keys() - STOCK_MODULES:
            raise ValueError("unknown production module")
        return self


@dataclass(frozen=True)
class PolicySnapshot:
    global_policy: _File
    account: _File | None

    def saved(self, module: str) -> _Entry:
        if self.account is None:
            return self.global_saved(module)
        return self.account.modules.get(module, _Entry(enabled=False, revision=1))

    def global_saved(self, module: str) -> _Entry:
        return self.global_policy.modules.get(module, _Entry(enabled=True, revision=1))

    def enabled(self, module: str) -> bool:
        assert self.account is not None
        ceiling = self.global_policy.modules.get(module)
        return (
            module in STOCK_MODULES
            and (ceiling is None or ceiling.enabled)
            and self.saved(module).enabled
        )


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

    def __init__(self, root: Path, subject: str, catalog: InstalledCatalog) -> None:
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", subject) is None:
            raise ValueError("invalid module controls lane")
        self._global = self._file(root / "global.json")
        self._account = self._file(root / f"account-{subject}.json")
        stock = {
            key: item.manifest
            for key, item in catalog.items()
            if key in STOCK_MODULES and not item.external
        }
        self._admin_fields = {
            key: MappingProxyType(dict(manifest.admin_fields)) for key, manifest in stock.items()
        }
        self._user_fields = {
            key: MappingProxyType(dict(manifest.user_fields)) for key, manifest in stock.items()
        }

    def fields(self, module: str, *, operator: bool) -> Mapping[str, ControlField]:
        declarations = self._admin_fields if operator else self._user_fields
        if module not in declarations:
            raise GatewayError(404, "not_found")
        return declarations[module]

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

    def details(self, module: str, snapshot: PolicySnapshot) -> dict:
        fields = self.fields(module, operator=snapshot.account is None)
        return {
            "fields": {
                key: spec.model_dump(mode="json", exclude_none=True) for key, spec in fields.items()
            },
            "values": dict(_resolved(fields, snapshot.saved(module)).values),
            "effective_revision": None,
            "apply_status": "host_not_wired" if fields else "not_applicable",
            "restart_required": any(spec.apply == "restart" for spec in fields.values()),
        }

    @staticmethod
    def _file(path: Path) -> PrivateSettingsFile:
        return PrivateSettingsFile(
            path, _LIMIT, "module_settings_unavailable", trusted_parents=True
        )

    def _read(self, file: PrivateSettingsFile, directory: int, *, operator: bool) -> _File:
        raw = file.read(directory)
        if raw is None:
            return _File(version=1, modules={})
        try:
            state = _File.model_validate(load_json_object(raw, max_bytes=_LIMIT))
            declarations = self._admin_fields if operator else self._user_fields
            for module, entry in state.modules.items():
                fields = declarations.get(module, {})
                if entry.values.keys() - fields.keys():
                    raise ValueError("unexpected stored keys")
                for key, value in entry.values.items():
                    fields[key].validate_value(value)
            return state
        except ValueError:
            raise GatewayError(503, "module_settings_unavailable") from None

    def _snapshot(self, directory: int, *, operator: bool) -> PolicySnapshot:
        return PolicySnapshot(
            self._read(self._global, directory, operator=True),
            None if operator else self._read(self._account, directory, operator=False),
        )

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
                if desired.values != _resolved(fields, current).values:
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
            file.write(directory, state.model_dump_json(exclude_defaults=True).encode() + b"\n")
            return snapshot
