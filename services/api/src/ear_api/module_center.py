"""A narrow same-origin surface for preinstalled, host-managed modules."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Literal

from ear_contracts.module_policy import PolicyId, policy_enabled
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.upstream import GatewayError

# Only these prewired controls may be sent to the broker, regardless of the catalog.
ModuleId = Literal["librechat", PolicyId]
LIMIT = 4096
TIMEOUT = 5.0


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ModuleControl(_Closed):
    enabled: bool
    expected_revision: int = Field(ge=1, le=2**53 - 1)


class ModuleStatus(_Closed):
    id: ModuleId
    category: Literal["preprocessing"]
    enabled: bool
    revision: int = Field(ge=1, le=2**53 - 1)
    state: Literal["running", "stopped", "starting", "stopping", "failed", "unknown", "manual"]
    pending: bool

    @model_validator(mode="after")
    def valid_admission_state(self):
        if self.id == "legacy_ear" and (
            self.pending or self.state != ("manual" if self.enabled else "stopped")
        ):
            raise ValueError("wrong manual state")
        if self.id != "legacy_ear" and self.state == "manual":
            raise ValueError("wrong manual state")
        if self.id == "location_upload" and (
            self.pending or self.state != ("unknown" if self.enabled else "stopped")
        ):
            raise ValueError("wrong location admission state")
        return self


class RetiredResultsStatus(_Closed):
    """Validate, then discard the row from an older host broker during upgrade."""

    id: Literal["results"]
    category: Literal["application"]
    enabled: bool
    revision: int = Field(ge=1, le=2**53 - 1)
    state: Literal["running", "stopped"]
    pending: Literal[False]

    @model_validator(mode="after")
    def valid_state(self):
        if self.state != ("running" if self.enabled else "stopped"):
            raise ValueError("wrong retired results state")
        return self


class ModuleList(_Closed):
    modules: list[ModuleStatus | RetiredResultsStatus] = Field(max_length=32)

    @model_validator(mode="after")
    def unique_ids(self):
        if len({item.id for item in self.modules}) != len(self.modules):
            raise ValueError("duplicate module status")
        return self


class ModuleCenter:
    def __init__(self, directory: Path, *, catalog: InstalledCatalog | None = None) -> None:
        self.directory = directory
        self.catalog = discover_installed_modules() if catalog is None else catalog

    def _request(self, payload: dict) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                conn.settimeout(TIMEOUT)
                conn.connect(str(self.directory / "module-center.sock"))
                conn.sendall(json.dumps(payload, separators=(",", ":")).encode() + b"\n")
                with conn.makefile("rb") as stream:
                    frame = stream.readline(LIMIT + 1)
                if len(frame) > LIMIT or not frame.endswith(b"\n"):
                    raise ValueError("invalid frame")
                reply = load_json_object(frame, max_bytes=LIMIT, authority=False)
            if reply.keys() == {"ok", "data"} and reply["ok"] is True:
                data = reply["data"]
                if isinstance(data, dict):
                    return data
            if reply == {"ok": False, "code": "conflict"}:
                raise GatewayError(409, "module_revision_conflict")
        except (OSError, ValueError, RecursionError):
            pass
        raise GatewayError(503, "module_center_unavailable")

    def list_modules(
        self, *, recording_configured: bool, location_configured: bool = False
    ) -> dict:
        try:
            result = ModuleList.model_validate(self._request({"op": "list"}))
        except ValidationError:
            raise GatewayError(503, "module_center_unavailable") from None
        observed = {item.id: item for item in result.modules if isinstance(item, ModuleStatus)}
        modules = []
        for module_id, installed in self.catalog.items():
            manifest = installed.manifest
            category = manifest.metadata.category
            status = observed.get(module_id)
            if status is not None and status.category != category:
                raise GatewayError(503, "module_center_unavailable")
            if module_id == "recording_upload" and not recording_configured:
                continue
            # Older brokers have no GPS policy descriptor; keep hiding that entry.
            if module_id == "location_upload" and (not location_configured or status is None):
                continue
            state = (
                status.model_dump()
                if status is not None
                else {
                    "id": module_id,
                    "category": category,
                    "enabled": None,
                    "revision": None,
                    "pending": False,
                    "state": "unknown",
                }
            )
            modules.append({**state, **manifest.presentation(), "manageable": status is not None})
        return {"modules": modules}

    def set(self, module_id: ModuleId, desired: ModuleControl) -> dict:
        installed = self.catalog.get(module_id)
        if installed is None:
            raise GatewayError(404, "not_found")
        if installed.manifest.metadata.category != "preprocessing":
            raise GatewayError(503, "module_center_unavailable")
        try:
            reply = self._request({"op": "set", "id": module_id, **desired.model_dump()})
            changed = ModuleStatus.model_validate(reply)
            if changed.id == module_id and changed.enabled == desired.enabled:
                return changed.model_dump()
        except ValidationError:
            pass
        raise GatewayError(503, "module_center_unavailable")

    def policy_enabled(self, module: PolicyId) -> bool:
        try:
            return policy_enabled(self.directory, module)
        except (OSError, ValueError, RecursionError):
            raise GatewayError(503, "module_center_unavailable") from None
