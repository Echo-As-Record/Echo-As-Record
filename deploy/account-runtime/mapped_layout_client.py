"""Host client for the mapped C32 layout CLI; no runtime or Docker auto-discovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import subprocess
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

from provision_accounts import HostInventory, Plan, UnknownOutcome, VerifiedLane, _encode

_Op = Literal["prepare", "verify", "publish", "purge"]
_STATUS: dict[_Op, str] = {"prepare": "prepared", "verify": "verified", "publish": "ready"}
_REQUEST_LIMIT = 1024
_REPLY_LIMIT = 64
_TIMEOUT = 12.0  # The helper's own deadline is 10 seconds, after startup.


@dataclass(frozen=True, slots=True, repr=False)
class MappedLayoutClient:
    """Bind fixed trusted launch code to a separately attested API view.

    launcher ends at the reviewed mapped_lane_layout.py script (no operation
    or config yet). Its stdin/stdout must be private, not a logged attach or
    TTY. The verifier must check the actual host UID/GID maps, exact API bind
    inodes and config, same public origin, and reduced launch privileges;
    merely checking argv or the helper's UID 10001 gate is not sufficient.
    is_unclaimed is a read-only probe in that same view: True only if both
    <registry>/<subject>.json and <resource_root>/<subject> are absent.
    Neither callback, launcher nor config path can come from a web request.
    """

    inventory: HostInventory
    resource_root: Path
    launcher: tuple[str, ...]
    api_config: Path
    view_is_verified: Callable[[HostInventory, Path, tuple[str, ...], Path], bool]
    is_unclaimed: Callable[[str], bool]

    def __post_init__(self) -> None:
        if (
            type(self.launcher) is not tuple
            or not self.launcher
            or any(type(arg) is not str or not arg or "\0" in arg for arg in self.launcher)
            or Path(self.launcher[0]).anchor != "/"
            or self.api_config.anchor != "/"
            or not self.api_config.name
            or ".." in self.api_config.parts
            or "\0" in str(self.api_config)
        ):
            raise ValueError("invalid mapped layout launch arguments")

    def check_view(self, inventory: HostInventory) -> None:
        if inventory == self.inventory:
            try:
                if (
                    self.view_is_verified(
                        inventory, self.resource_root, self.launcher, self.api_config
                    )
                    is True
                ):
                    return
            except Exception:
                pass  # The verifier may know protected configuration; don't surface details.
        raise ValueError("mapped layout view not verified")

    def require_unclaimed(self, subject: str) -> None:
        self.check_view(self.inventory)
        try:
            if self.is_unclaimed(subject) is True:
                return
        except Exception:
            pass
        raise UnknownOutcome("mapped publication or resources not proven absent")

    def prepare(self, plan: Plan) -> None:
        self._call("prepare", plan)

    def verify(self, plan: Plan) -> None:
        self._call("verify", plan)

    def verify_blank(self, plan: Plan) -> None:
        self._call("verify", plan, blank=True)

    def publish(self, plan: Plan, verified: VerifiedLane) -> None:
        self._call("publish", plan, verified)

    def _call(
        self,
        operation: _Op,
        plan: Plan,
        verified: VerifiedLane | None = None,
        *,
        blank: bool = False,
    ) -> None:
        self.check_view(self.inventory)
        request: dict = {"version": 1, "subject": plan.subject, "claim": plan.claim}
        if blank:
            request["blank"] = True
        if verified is not None:
            request.update(
                storage_port=plan.storage_port,
                binding_token=plan.binding_token,
                storage_token=verified.storage_token,
            )
        expected = _encode({"status": _STATUS[operation]})
        try:
            if self._exchange(operation, _encode(request)) == expected:
                return
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        # This may have committed. Never include child output or the request in errors.
        raise UnknownOutcome("mapped layout result unavailable")

    def _exchange(self, operation: _Op, data: bytes) -> bytes:
        if len(data) > _REQUEST_LIMIT:
            raise ValueError("oversized mapped layout request")
        deadline = monotonic() + (135 if operation == "purge" else _TIMEOUT)
        proc = subprocess.Popen(
            (*self.launcher, operation, str(self.api_config)),
            cwd="/",
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            close_fds=True,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            # A single small write on a fresh private pipe, with EOF as the delimiter.
            with proc.stdin:
                if proc.stdin.write(data) != len(data):
                    raise ValueError("short mapped layout request")
            reply = bytearray()
            limit = 96 if operation == "purge" else _REPLY_LIMIT
            with proc.stdout, selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    if (
                        not selector.select(max(0, deadline - monotonic()))
                        or monotonic() >= deadline
                    ):
                        raise TimeoutError
                    chunk = os.read(proc.stdout.fileno(), limit + 1 - len(reply))
                    if not chunk:
                        break
                    reply.extend(chunk)
                    if len(reply) > limit:
                        raise ValueError("oversized mapped layout response")
            if proc.wait(timeout=max(0, deadline - monotonic())) != 0 or monotonic() >= deadline:
                raise ValueError("mapped layout worker failed")
            return bytes(reply)
        finally:
            proc.stdin.close()
            proc.stdout.close()
            if proc.poll() is None:
                # Killing the launcher is not proof that its worker did not commit.
                with suppress(ProcessLookupError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=0.2)


@dataclass(frozen=True, slots=True, repr=False)
class MappedPurgeAdapter:
    """Constructed by the trusted owner from one drained, pending directory intent."""

    layout: MappedLayoutClient
    logical: str
    physical: str
    revision: int

    def _op(self, action, lane=None, proof=None):
        self.layout.check_view(self.layout.inventory)
        body = dict(
            version=1,
            logical=self.logical,
            physical=self.physical,
            revision=self.revision,
            action=action,
        )
        if lane is not None:
            if lane.plan.subject != self.physical:
                raise UnknownOutcome("wrong purge plan")
            body["claim"] = lane.plan.claim
            if action == "capture":
                body.update(
                    binding_digest=hashlib.sha256(lane.plan.binding_token.encode()).hexdigest(),
                    storage_port=lane.plan.storage_port,
                )
        if proof is not None:
            if (
                not isinstance(proof, dict)
                or set(proof) != {"digest"}
                or not isinstance(proof["digest"], str)
                or not re.fullmatch("[0-9a-f]{64}", proof["digest"])
            ):
                raise UnknownOutcome("invalid purge evidence")
            body["digest"] = proof["digest"]
        try:
            reply = json.loads(self.layout._exchange("purge", _encode(body)))
            status = reply["status"]
            if (
                set(reply) == {"status"}
                and isinstance(status, str)
                and (
                    re.fullmatch("[0-9a-f]{64}", status)
                    if action == "capture"
                    else status == "absent"
                )
            ):
                return status
        except Exception:
            pass
        raise UnknownOutcome("mapped purge not proven")

    def capture(self, lane):
        return {"digest": self._op("capture", lane)}

    def remove(self, lane, proof, guard):
        if guard() is False:
            raise UnknownOutcome("purge no longer admitted")
        self._op("remove", lane, proof)

    def absent(self, lane, proof):
        return self._op("absent", lane, proof) == "absent"

    def remove_uninitialized(self, logical_subject, guard):
        if logical_subject != self.logical or self.physical != self.logical or guard() is False:
            raise UnknownOutcome("wrong empty lane")
        proof = {"digest": self._op("capture")}
        if guard() is False:
            raise UnknownOutcome("purge no longer admitted")
        self._op("remove", proof=proof)

    def uninitialized_absent(self, logical_subject):
        return logical_subject == self.logical == self.physical and self._op("absent") == "absent"
