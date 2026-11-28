"""A narrow same-origin surface for preinstalled, host-managed modules."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Literal

from ear_contracts.module_policy import PolicyId, policy_enabled
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ear_api.models import load_json_object
from ear_api.module_manifests import BUILTIN_MANIFESTS
from ear_api.upstream import GatewayError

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
    category: Literal["preprocessing", "application"]
    enabled: bool
    revision: int = Field(ge=1, le=2**53 - 1)
    state: Literal["running", "stopped", "starting", "stopping", "failed", "unknown", "manual"]
    pending: bool

    @model_validator(mode="after")
    def valid_category(self):
        if (self.id == "results") != (self.category == "application"):
            raise ValueError("wrong category")
        if self.id == "legacy_ear" and (
            self.pending or self.state != ("manual" if self.enabled else "stopped")
        ):
            raise ValueError("wrong manual state")
        if self.id != "legacy_ear" and self.state == "manual":
            raise ValueError("wrong manual state")
        return self


class ModuleList(_Closed):
    modules: list[ModuleStatus] = Field(min_length=4, max_length=4)

    @model_validator(mode="after")
    def valid_ids(self):
        if {item.id for item in self.modules} != {
            "librechat",
            "results",
            "legacy_ear",
            "recording_upload",
        }:
            raise ValueError("wrong modules")
        return self


class ModuleCenter:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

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

    def list_modules(self, *, recording_configured: bool) -> dict:
        try:
            result = ModuleList.model_validate(self._request({"op": "list"}))
            observed = {item.id: item for item in result.modules}
            if observed.keys() != BUILTIN_MANIFESTS.keys() or any(
                observed[id].category != manifest.metadata.category
                for id, manifest in BUILTIN_MANIFESTS.items()
            ):
                raise GatewayError(503, "module_center_unavailable")
            return {
                "modules": [
                    {**observed[id].model_dump(), **manifest.presentation()}
                    for id, manifest in BUILTIN_MANIFESTS.items()
                    if recording_configured or id != "recording_upload"
                ]
            }
        except ValidationError:
            raise GatewayError(503, "module_center_unavailable") from None

    def set(self, module_id: ModuleId, desired: ModuleControl) -> dict:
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
