"""Central settings for trusted, host-bound modules, not plugin registration or ACLs."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.models import MAX_REVISION, load_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

_MAX_FILE_BYTES = 512 * 1024
_MAX_MODULES = 16
_MAX_FIELDS = 16
_MAX_INTEGER = (1 << 53) - 1  # Exact round trips through JSON/browser clients.
_NAME = re.compile(r"[a-z][a-z0-9_]{0,54}")
_CREDENTIAL_NAME = re.compile(
    r"(?:^|_)(?:token|password|passwd|secret|credential|credentials|api_key|private_key)(?:_|$)"
)
_ENV_REF = re.compile(r"env:[A-Z][A-Z0-9_]{0,63}")


def _valid_name(name: str) -> bool:
    # The shared decoder interprets these revision keys even in nested maps.
    return (
        name not in {"expected_revision", "expected_version"} and _NAME.fullmatch(name) is not None
    )


SettingValue = bool | int | float | str | None
Revision = Annotated[int, Field(ge=1, le=MAX_REVISION)]


class _Strict(BaseModel):
    model_config = ConfigDict(
        strict=True,
        extra="forbid",
        frozen=True,
        hide_input_in_errors=True,
        allow_inf_nan=False,
        revalidate_instances="always",
    )


class SettingSpec(_Strict):
    type: Literal["boolean", "integer", "number", "string", "credential_ref"]
    label: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=300)
    default: SettingValue
    apply: Literal["live", "restart"] = "live"
    min: int | float | None = None
    max: int | float | None = None
    min_length: int | None = Field(default=None, ge=0, le=512)
    max_length: int | None = Field(default=None, ge=0, le=512)

    @model_validator(mode="after")
    def check_spec(self) -> Self:
        for text in (self.label, self.description):
            text.encode("utf-8")
            if not text.strip():
                raise ValueError("metadata must not be blank")
        for bound in (self.min, self.max):
            if bound is None:
                continue
            if self.type not in {"integer", "number"}:
                raise ValueError("numeric bounds require numeric type")
            if isinstance(bound, int) and abs(bound) <= _MAX_INTEGER:
                continue
            if self.type != "number" or not isinstance(bound, float) or not math.isfinite(bound):
                raise ValueError("invalid numeric bound")
        if self.type != "string" and (self.min_length is not None or self.max_length is not None):
            raise ValueError("text bounds require string type")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("inverted numeric bounds")
        if (self.min_length or 0) > (512 if self.max_length is None else self.max_length):
            raise ValueError("inverted text bounds")
        self.validate_value(self.default)
        return self

    def validate_value(self, value: SettingValue) -> None:
        if self.type == "boolean" and type(value) is bool:
            return
        if (
            self.type in {"integer", "number"}
            and (
                (type(value) is int and abs(value) <= _MAX_INTEGER)
                or (type(value) is float and self.type == "number" and math.isfinite(value))
            )
            and (self.min is None or value >= self.min)
            and (self.max is None or value <= self.max)
        ):
            return
        if self.type == "string" and isinstance(value, str):
            value.encode("utf-8")
            maximum = 512 if self.max_length is None else self.max_length
            if (self.min_length or 0) <= len(value) <= maximum:
                return
        if self.type == "credential_ref" and (
            value is None or (isinstance(value, str) and _ENV_REF.fullmatch(value))
        ):
            return
        raise ValueError("invalid setting value")


class ModuleSettingsChange(_Strict):
    expected_revision: Revision
    values: dict[str, SettingValue] = Field(max_length=_MAX_FIELDS)


def validate_fields(fields: Mapping[str, SettingSpec]) -> None:
    for key, spec in fields.items():
        if not _valid_name(key) or (spec.type != "credential_ref" and _CREDENTIAL_NAME.search(key)):
            raise ValueError("invalid setting name or credential field")


def _validate_values(fields: Mapping[str, SettingSpec], values: Mapping[str, SettingValue]) -> None:
    if values.keys() != fields.keys():
        raise ValueError("exact declared setting keys required")
    for key, spec in fields.items():
        spec.validate_value(values[key])


class _Entry(_Strict):
    fields: dict[str, SettingSpec] = Field(min_length=1, max_length=_MAX_FIELDS)
    revision: Revision
    stored: dict[str, SettingValue]
    effective_revision: Revision | None
    effective: dict[str, SettingValue] | None

    @model_validator(mode="after")
    def check_entry(self) -> Self:
        validate_fields(self.fields)
        _validate_values(self.fields, self.stored)
        if self.effective is None:
            if self.effective_revision is not None:
                raise ValueError("effective settings missing")
        else:
            _validate_values(self.fields, self.effective)
            if self.effective_revision is None or self.effective_revision > self.revision:
                raise ValueError("invalid effective revision")
            if self.effective_revision == self.revision and self.effective != self.stored:
                raise ValueError("effective settings do not match revision")
        return self

    def restart_required(self) -> bool:
        return any(
            spec.apply == "restart"
            and (self.effective is None or self.effective[key] != self.stored[key])
            for key, spec in self.fields.items()
        )


class _File(_Strict):
    version: int = Field(ge=1, le=1)
    modules: dict[str, _Entry] = Field(max_length=_MAX_MODULES)

    @model_validator(mode="after")
    def check_ids(self) -> Self:
        if any(not _valid_name(key) for key in self.modules):
            raise ValueError("invalid module ID")
        return self


class ModuleSettingsSummary(TypedDict):
    module_id: str
    revision: int
    effective_revision: int | None
    restart_required: bool


class ModuleSettingsSnapshot(ModuleSettingsSummary):
    fields: dict[str, dict[str, Any]]
    stored: dict[str, SettingValue]
    effective: dict[str, SettingValue] | None


def _summary(module_id: str, entry: _Entry) -> ModuleSettingsSummary:
    return {
        "module_id": module_id,
        "revision": entry.revision,
        "effective_revision": entry.effective_revision,
        "restart_required": entry.restart_required(),
    }


def _snapshot(module_id: str, entry: _Entry) -> ModuleSettingsSnapshot:
    return {
        **_summary(module_id, entry),
        "fields": {key: spec.model_dump() for key, spec in entry.fields.items()},
        "stored": dict(entry.stored),
        "effective": None if entry.effective is None else dict(entry.effective),
    }


class ModuleSettingsBinding:
    """Pass only this namespace-bound handle to a trusted consumer, never the store."""

    def __init__(self, store: ModuleSettingsStore, module_id: str) -> None:
        self.__store, self.__module_id = store, module_id

    def register(self, fields: Mapping[str, Mapping[str, Any]]) -> ModuleSettingsSnapshot:
        """Declare fields only. Identical declarations are safe to repeat on restart."""
        return self.__store._register(self.__module_id, fields)

    def read(self) -> ModuleSettingsSnapshot:
        return self.__store.get(self.__module_id)

    def acknowledge(self, revision: int, *, restarted: bool = False) -> ModuleSettingsSnapshot:
        """Confirm the exact snapshot already applied, never supply replacement values."""
        return self.__store._acknowledge(self.__module_id, revision, restarted=restarted)


class ModuleSettingsStore:
    """Host/admin side. Cooperating processes may open the same private local file."""

    def __init__(self, path: Path) -> None:
        self._file = PrivateSettingsFile(path, _MAX_FILE_BYTES, "module_settings_unavailable")

    def bind(self, module_id: str) -> ModuleSettingsBinding:
        """Trusted host only: use a provisioned constant, not an input/claimed identity."""
        if not _valid_name(module_id):
            raise ValueError("invalid module ID")
        return ModuleSettingsBinding(self, module_id)

    def list_modules(self) -> list[ModuleSettingsSummary]:
        with self._locked(write=False) as directory:
            return [
                _summary(key, item) for key, item in sorted(self._read(directory).modules.items())
            ]

    def get(self, module_id: str) -> ModuleSettingsSnapshot:
        with self._locked(write=False) as directory:
            return _snapshot(module_id, self._entry(self._read(directory), module_id))

    def update(self, module_id: str, update: ModuleSettingsChange) -> ModuleSettingsSnapshot:
        update = ModuleSettingsChange.model_validate(update)
        with self._locked(write=True) as directory:
            state = self._read(directory)
            current = self._entry(state, module_id)
            if current.revision != update.expected_revision:
                raise GatewayError(409, "module_settings_conflict")
            _validate_values(current.fields, update.values)
            if current.stored == update.values:
                return _snapshot(module_id, current)
            if current.revision == MAX_REVISION:
                raise GatewayError(409, "module_settings_revision_exhausted")
            updated = current.model_copy(
                update={"stored": update.values, "revision": current.revision + 1}
            )
            state.modules[module_id] = updated
            self._write(directory, state)
            return _snapshot(module_id, updated)

    def _register(
        self, module_id: str, fields: Mapping[str, Mapping[str, Any]]
    ) -> ModuleSettingsSnapshot:
        if not 1 <= len(fields) <= _MAX_FIELDS:
            raise ValueError("invalid number of settings")
        specs = {key: SettingSpec.model_validate(spec) for key, spec in fields.items()}
        initial = _Entry(
            fields=specs,
            revision=1,
            stored={key: spec.default for key, spec in specs.items()},
            effective_revision=None,
            effective=None,
        )
        with self._locked(write=True) as directory:
            state = self._read(directory)
            current = state.modules.get(module_id)
            if current is not None:
                if current.fields != initial.fields:
                    raise GatewayError(409, "module_settings_schema_conflict")
                return _snapshot(module_id, current)
            if len(state.modules) == _MAX_MODULES:
                raise GatewayError(409, "module_settings_capacity")
            state.modules[module_id] = initial
            self._write(directory, state)
            return _snapshot(module_id, initial)

    def _acknowledge(
        self, module_id: str, revision: int, *, restarted: bool
    ) -> ModuleSettingsSnapshot:
        if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
            raise ValueError("invalid revision")
        if type(restarted) is not bool:
            raise ValueError("invalid restart flag")
        with self._locked(write=True) as directory:
            state = self._read(directory)
            current = self._entry(state, module_id)
            if current.revision != revision:
                raise GatewayError(409, "module_settings_conflict")
            if current.effective_revision == revision:
                return _snapshot(module_id, current)
            if current.restart_required() and not restarted:
                raise GatewayError(409, "module_settings_restart_required")
            updated = current.model_copy(
                update={"effective": current.stored, "effective_revision": revision}
            )
            state.modules[module_id] = updated
            self._write(directory, state)
            return _snapshot(module_id, updated)

    @staticmethod
    def _entry(state: _File, module_id: str) -> _Entry:
        if not _valid_name(module_id) or module_id not in state.modules:
            raise GatewayError(404, "not_found")
        return state.modules[module_id]

    def _locked(self, *, write: bool):
        return self._file.locked(write=write)

    def _read(self, directory: int) -> _File:
        data = self._file.read(directory)
        if data is None:
            return _File(version=1, modules={})
        try:
            return _File.model_validate(
                load_json_object(data, max_bytes=_MAX_FILE_BYTES, authority=False)
            )
        except ValueError:
            raise GatewayError(503, "module_settings_unavailable") from None

    def _write(self, directory: int, state: _File) -> None:
        data = (json.dumps(state.model_dump(), ensure_ascii=False, allow_nan=False) + "\n").encode()
        if len(data) > _MAX_FILE_BYTES:
            raise GatewayError(409, "module_settings_capacity")
        self._file.write(directory, data)
