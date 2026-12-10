"""A narrow same-origin surface for preinstalled, host-managed modules."""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Mapping
from pathlib import Path
from stat import S_ISREG
from typing import Literal, cast, get_args

from ear_contracts.module_policy import PolicyId, policy_enabled
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.upstream import GatewayError

# Only these prewired controls may be sent to the broker, regardless of the catalog.
ModuleId = Literal["librechat", PolicyId]
ControlCategory = Literal["collection", "preprocessing"]
LIMIT = 4096
TIMEOUT = 5.0


def _control_category(module_id: ModuleId) -> ControlCategory:
    return "collection" if module_id == "legacy_ear" else "preprocessing"


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ModuleControl(_Closed):
    enabled: bool
    expected_revision: int = Field(ge=1, le=2**53 - 1)


class ModuleStatus(_Closed):
    id: ModuleId
    category: ControlCategory
    enabled: bool
    revision: int = Field(ge=1, le=2**53 - 1)
    state: Literal["running", "stopped", "starting", "stopping", "failed", "unknown", "manual"]
    pending: bool

    @model_validator(mode="after")
    def valid_admission_state(self):
        # Existing brokers still report legacy_ear under preprocessing. Only
        # this fixed ID may differ from its current management category.
        if self.id != "legacy_ear" and self.category != _control_category(self.id):
            raise ValueError("wrong runtime category")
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


def _recent_ready(directory: Path | None, module_id: str) -> bool:
    if directory is None:
        return False
    ready = directory / module_id / "ready"
    try:
        if ready.resolve(strict=True) != ready:
            return False
        info = ready.lstat()
        return (
            S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_size == 0
            and -5 <= time.time() - info.st_mtime <= 60
        )
    except (OSError, RuntimeError):
        return False


class ModuleCenter:
    def __init__(
        self,
        directory: Path | None,
        *,
        catalog: InstalledCatalog | None = None,
        runtime: Path | None = None,
    ) -> None:
        self.directory = directory
        self.catalog = discover_installed_modules() if catalog is None else catalog
        self.runtime = runtime

    def _request(self, payload: dict) -> dict:
        if self.directory is None:
            raise GatewayError(404, "not_found")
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
        self,
        *,
        configured: set[str] | None = None,
        recording_configured: bool = False,
        location_configured: bool = False,
        plugin_enabled: Mapping[str, bool] | None = None,
    ) -> dict:
        if configured is not None:
            recording_configured = "recording_upload" in configured
            location_configured = "location_upload" in configured
        observed: dict[str, ModuleStatus] = {}
        if self.directory is not None:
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
            if status is not None and _control_category(status.id) != category:
                raise GatewayError(503, "module_center_unavailable")
            if module_id == "recording_upload" and not recording_configured:
                continue
            # Older brokers have no GPS policy descriptor; keep hiding that entry.
            if module_id == "location_upload" and (
                not location_configured or (self.directory is not None and status is None)
            ):
                continue
            state = (
                status.model_dump()
                if status is not None
                else {
                    "id": module_id,
                    "enabled": None,
                    "revision": None,
                    "pending": False,
                    "state": "unknown",
                }
            )
            if installed.external:
                state.update(
                    {
                        "enabled": (plugin_enabled or {}).get(module_id),
                        "state": "running" if _recent_ready(self.runtime, module_id) else "unknown",
                        "external": True,
                        "installed": True,
                        "has_view": installed.web_view() is not None,
                    }
                )
            modules.append(
                {
                    **state,
                    **manifest.presentation(),
                    "category": category,
                    "manageable": status is not None,
                }
            )
        return {"modules": modules}

    def set(self, module_id: ModuleId, desired: ModuleControl) -> dict:
        installed = self.catalog.get(module_id)
        if installed is None:
            raise GatewayError(404, "not_found")
        category = installed.manifest.metadata.category
        if category != _control_category(module_id):
            raise GatewayError(503, "module_center_unavailable")
        try:
            reply = self._request({"op": "set", "id": module_id, **desired.model_dump()})
            changed = ModuleStatus.model_validate(reply)
            if changed.id == module_id and changed.enabled == desired.enabled:
                return {**changed.model_dump(), "category": category}
        except ValidationError:
            pass
        raise GatewayError(503, "module_center_unavailable")

    def policy_enabled(self, module: str) -> bool:
        if self.directory is None:
            return True
        if module not in get_args(PolicyId):
            return False  # A legacy host directory cannot authorize a new interface.
        try:
            return policy_enabled(self.directory, cast(PolicyId, module))
        except (OSError, ValueError, RecursionError):
            raise GatewayError(503, "module_center_unavailable") from None
