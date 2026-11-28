"""A narrow same-origin surface for two preinstalled, host-managed modules."""

from __future__ import annotations

import json
import os
import socket
import stat
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ear_api.models import load_json_object
from ear_api.upstream import GatewayError

ModuleId = Literal["librechat", "results"]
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
    state: Literal["running", "stopped", "starting", "stopping", "failed", "unknown"]
    pending: bool

    @model_validator(mode="after")
    def valid_category(self):
        if (self.id == "results") != (self.category == "application"):
            raise ValueError("wrong category")
        return self


class ModuleList(_Closed):
    modules: list[ModuleStatus] = Field(min_length=2, max_length=2)

    @model_validator(mode="after")
    def valid_ids(self):
        if {item.id for item in self.modules} != {"librechat", "results"}:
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

    def list_modules(self) -> dict:
        try:
            return ModuleList.model_validate(self._request({"op": "list"})).model_dump()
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

    def results_enabled(self) -> bool:
        try:
            path = self.directory / "module-center-state.json"
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
                    raise ValueError("invalid state file")
                state = load_json_object(stream.read(LIMIT + 1), max_bytes=LIMIT, authority=False)
            enabled = state.get("results_enabled")
            if (
                type(state.get("version")) is int
                and state["version"] == 1
                and type(enabled) is bool
            ):
                return enabled
        except (OSError, ValueError, RecursionError):
            pass
        raise GatewayError(503, "module_center_unavailable")
