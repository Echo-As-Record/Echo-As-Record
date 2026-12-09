"""Instance admin intent for the host-managed device worker. Never runs host commands."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path

from starlette.types import Receive, Scope, Send

from ear_api.boundary import response
from ear_api.models import load_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

PATH = "/v1/admin/device-exchange/module"
_MAX_REV = 2**53 - 1
_ERROR = "device_module_unavailable"


def _revision(value: object) -> bool:
    return type(value) is int and 0 <= value <= _MAX_REV


def _record(raw: bytes | None) -> dict | None:
    if raw is None:
        return None
    try:
        row = load_json_object(raw, max_bytes=512, authority=True)
        if (
            row.keys() == {"revision", "enabled"}
            and _revision(row["revision"])
            and type(row["enabled"]) is bool
        ):
            return row
    except (GatewayError, ValueError, RecursionError):
        pass
    raise GatewayError(503, _ERROR)


class DeviceModule:
    """Bounded, single-writer CAS. A host acknowledgment is not a live health check."""

    def __init__(self, directory: str, *, receipt_directory: Path | None = None) -> None:
        root = Path(directory)
        if not root.is_absolute() or ".." in root.parts:
            raise ValueError("absolute private device module directory required")
        self.intent = PrivateSettingsFile(root / "desired.json", 512, _ERROR)
        self.receipt = PrivateSettingsFile(
            (receipt_directory or root) / "observed.json", 512, _ERROR
        )

    def _observed(self, fd: int) -> dict | None:
        if self.receipt.path.parent == self.intent.path.parent:
            return _record(self.receipt.read(fd))
        # Portable workers can acknowledge intent but cannot rewrite it.
        with self.receipt.locked(write=False) as receipt_fd:
            return _record(self.receipt.read(receipt_fd))

    def apply(self, command: dict | None) -> dict:
        if command is not None and (
            command.keys() != {"revision", "action"}
            or not _revision(command["revision"])
            or command["action"] not in ("enable", "disable", "restart")
        ):
            raise GatewayError(422, "invalid_request")
        with self.intent.locked(write=command is not None) as fd:
            current = _record(self.intent.read(fd)) or {"revision": 0, "enabled": False}
            receipt = self._observed(fd)
            if receipt is not None and (
                receipt["revision"] > current["revision"]
                or (receipt["revision"] == current["revision"] and receipt != current)
            ):
                raise GatewayError(503, _ERROR)
            if command is not None:
                action = command["action"]
                if (
                    command["revision"] != current["revision"]
                    or current["revision"] == _MAX_REV
                    or (action == "enable") == current["enabled"]
                ):
                    raise GatewayError(409, "conflict")
                current = {"revision": current["revision"] + 1, "enabled": action != "disable"}
                self.intent.write(fd, json.dumps(current).encode("ascii"))
            return {**current, "observed": receipt}

    async def dispatch(
        self, scope: Scope, receive: Receive, send: Send, *, recheck: Callable[[], Awaitable[None]]
    ) -> None:
        raw = scope["ear_api.body"]
        if scope.get("query_string") or (scope["method"] == "GET" and raw):
            raise GatewayError(422, "invalid_request")
        command = None
        if scope["method"] == "PUT":
            if [v for k, v in scope["headers"] if k == b"content-type"] != [b"application/json"]:
                raise GatewayError(422, "invalid_request")
            command = load_json_object(raw, max_bytes=512, authority=False)
        await recheck()
        result = await asyncio.to_thread(self.apply, command)
        await response(result)(scope, receive, send)
