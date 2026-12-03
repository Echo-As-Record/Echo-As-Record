"""Caller-visible interactions with worker-owned, account-local module stores."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from ear_module_sdk.interactions import (
    InteractionCapacity,
    InteractionConflict,
    InteractionNotFound,
    InteractionUnavailable,
    ModuleInteractions,
)
from pydantic import BaseModel, ConfigDict, Field

from ear_api.boundary import USER_MODULE_REVISION_MAX
from ear_api.interaction_paths import InteractionPaths
from ear_api.module_manifests import InstalledCatalog, ModuleInteraction, ModuleMetadata
from ear_api.module_settings import SettingSpec, SettingValue
from ear_api.upstream import GatewayError

_SCHEMA_KEYS = {"type", "label", "description", "min", "max", "min_length", "max_length"}


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class SettingsInput(_Input):
    expected_revision: int = Field(ge=1, le=USER_MODULE_REVISION_MAX)
    values: dict[str, SettingValue] = Field(max_length=16)


class JobInput(_Input):
    request_id: str = Field(min_length=36, max_length=36)
    payload: dict[str, SettingValue] = Field(max_length=16)


def _validate_values(fields: Mapping[str, SettingSpec], values: dict[str, SettingValue]) -> None:
    if fields.keys() != values.keys():
        raise ValueError("exact declared fields required")
    for key, spec in fields.items():
        spec.validate_value(values[key])


def _schema(fields: Mapping[str, SettingSpec]) -> dict[str, Any]:
    return {
        key: spec.model_dump(mode="json", include=_SCHEMA_KEYS, exclude_none=True)
        for key, spec in fields.items()
    }


def _summary(metadata: ModuleMetadata, interaction: ModuleInteraction) -> dict[str, Any]:
    return {
        "module_id": metadata.id,
        "name": metadata.name,
        "description": metadata.description,
        "category": metadata.category,
        "version": metadata.version,
        "has_settings": bool(interaction.settings),
        "has_jobs": interaction.job_fields is not None,
    }


def _settings(store: ModuleInteractions, interaction: ModuleInteraction) -> dict[str, Any]:
    current = store.settings()
    try:
        _validate_values(interaction.settings, current["values"])
    except ValueError:
        # Manifest/store drift is an operator issue, not a browser field error.
        raise GatewayError(503, "store_unavailable") from None
    return {"revision": current["revision"], "values": current["values"]}


def _job(data: dict[str, Any], *, result: bool = False) -> dict[str, Any]:
    job = {"request_id": data["request_id"], "state": data["state"]}
    # The SDK contract requires workers to return only caller-visible data.
    if result and job["state"] == "succeeded":
        job["result"] = data["result"]
    return job


class UserModules:
    def __init__(self, catalog: InstalledCatalog, paths: InteractionPaths) -> None:
        self._paths = paths
        self._modules = {
            module_id: (installed.manifest.metadata, installed.manifest.interaction)
            for module_id, installed in catalog.items()
            if installed.manifest.interaction is not None
        }

    def list(self, subject: str) -> dict[str, Any]:
        return {
            "items": [
                _summary(metadata, interaction)
                for module_id, (metadata, interaction) in self._modules.items()
                if self._paths.module(subject, module_id) is not None
            ]
        }

    @contextmanager
    def _module(
        self, subject: str, module_id: str, *, settings: bool = False, jobs: bool = False
    ) -> Iterator[tuple[ModuleMetadata, ModuleInteraction, ModuleInteractions]]:
        module = self._modules.get(module_id)
        if module is None:
            raise GatewayError(404, "not_found")
        metadata, interaction = module
        path = self._paths.module(subject, metadata.id)
        if (
            path is None
            or (settings and not interaction.settings)
            or (jobs and interaction.job_fields is None)
        ):
            raise GatewayError(404, "not_found")
        try:
            yield metadata, interaction, ModuleInteractions(path)
        except InteractionConflict as exc:
            raise GatewayError(409, exc.code) from None
        except InteractionNotFound as exc:
            raise GatewayError(404, exc.code) from None
        except InteractionUnavailable:
            raise GatewayError(503, "store_unavailable") from None
        except InteractionCapacity as exc:
            raise GatewayError(409, exc.code) from None

    def detail(self, subject: str, module_id: str) -> dict[str, Any]:
        with self._module(subject, module_id) as (metadata, interaction, store):
            current = _settings(store, interaction)
            return {
                **_summary(metadata, interaction),
                "settings_fields": _schema(interaction.settings),
                "job_fields": (
                    None if interaction.job_fields is None else _schema(interaction.job_fields)
                ),
                "job_label": interaction.job_label,
                "settings": current if interaction.settings else None,
                "jobs": []
                if interaction.job_fields is None
                else [_job(job) for job in store.jobs()],
            }

    def update(self, subject: str, module_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        with self._module(subject, module_id, settings=True) as (_, interaction, store):
            change = SettingsInput.model_validate(raw)
            _validate_values(interaction.settings, change.values)
            _settings(store, interaction)
            return store.update_settings(change.expected_revision, change.values)

    def submit(self, subject: str, module_id: str, raw: dict[str, Any]) -> dict[str, Any]:
        with self._module(subject, module_id, jobs=True) as (_, interaction, store):
            job = JobInput.model_validate(raw)
            assert interaction.job_fields is not None
            _validate_values(interaction.job_fields, job.payload)
            _settings(store, interaction)
            return _job(store.submit(job.request_id, job.payload), result=True)

    def jobs(self, subject: str, module_id: str) -> dict[str, Any]:
        with self._module(subject, module_id, jobs=True) as (_, _, store):
            return {"items": [_job(job) for job in store.jobs()]}

    def job(self, subject: str, module_id: str, request_id: str) -> dict[str, Any]:
        with self._module(subject, module_id, jobs=True) as (_, _, store):
            return _job(store.job(request_id), result=True)
