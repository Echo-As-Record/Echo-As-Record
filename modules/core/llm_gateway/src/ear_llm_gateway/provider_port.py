"""Private one-account model port for a networkless Gateway. No generic network RPC.

The host supplies the socket, key and account profile. The jailed Gateway still owns
caller preflight, call reservation, schema and durable receipts. This port is only its
provider implementation. A lost reply is an unknown outcome, never retry permission.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import os
import re
import socket
import struct
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from ear_contracts import LLMUsage, is_id

from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.models import (
    CallRequest,
    GatewayError,
    PreparedCall,
    ProviderFailure,
    ProviderResult,
)
from ear_llm_gateway.openai_compatible import valid_model_id
from ear_llm_gateway.output_json import encode, strict_json

REQUEST_BYTES = 270 * 1024
RESPONSE_BYTES = 2 * 1024 * 1024
# The stock portable Gateway never grants a provider a longer attempt.
PORT_TIMEOUT = 60
PURPOSES = frozenset(
    {"segmentation", "merge_activities", "selection", "generation", "consolidation"}
)


def port_key(secret: str) -> bytes:
    # Derive an account-specific, role-separated port proof; neither model nor DB key crosses.
    return hmac.digest(
        secret.encode("ascii"), b"EAR/portable/private-model-provider/v1", hashlib.sha256
    )


def _exact(sock: socket.socket, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        sock.settimeout(remaining)
        chunk = sock.recv(min(65536, size - len(data)))
        if not chunk:
            raise ConnectionError
        data.extend(chunk)
    return bytes(data)


def _read(sock: socket.socket, limit: int, deadline: float) -> dict:
    size = int.from_bytes(_exact(sock, 4, deadline), "big")
    if not 0 < size <= limit:
        raise ValueError("provider_frame_limit")
    value = strict_json(_exact(sock, size, deadline))
    if not isinstance(value, dict):
        raise ValueError("invalid_provider_frame")
    return value


def _frame(document: dict, limit: int) -> bytes:
    body = encode(document)
    if len(body) > limit:
        raise ValueError("provider_frame_limit")
    return len(body).to_bytes(4, "big") + body


def _allowed(call: CallRequest) -> bool:
    return (
        call.module == "extraction"
        and call.model == "default"
        and call.purpose in PURPOSES
        and is_id(call.root_feedback_id)
        and is_id(call.run_id)
        and call.depth == 0
        and call.request_event_id is None
        and not call.additional_causes
    )


def handle(
    stream: socket.socket, resolve: Callable[[], tuple[str, AccountProfileProvider]], key: bytes
) -> None:
    """Serve exactly one bounded operation; never reflect errors, credentials or private URLs."""
    _, uid, _ = struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.geteuid():
        return
    deadline = time.monotonic() + 3
    if not hmac.compare_digest(_exact(stream, len(key), deadline), key):
        return
    request = _read(stream, REQUEST_BYTES, deadline)
    if request == {"op": "describe"}:
        policy, account = resolve()
        model, revision = account.describe()
        reply = {"model": model, "revision": revision, "policy": policy}
    elif (
        set(request) == {"op", "call", "model", "revision", "timeout", "policy"}
        and request["op"] == "generate"
    ):
        call = CallRequest.model_validate(request["call"])
        timeout = request["timeout"]
        if (
            not _allowed(call)
            or type(timeout) not in (int, float)
            or not math.isfinite(timeout)
            or not 0 < timeout <= PORT_TIMEOUT
            or type(request["revision"]) is not int
        ):
            raise ValueError("invalid_provider_operation")
        # Re-read the private profile on every actual dispatch. A changed model, key or
        # destination revision between admission and execution must not receive this request.
        policy, account = resolve()
        if request["policy"] != policy:
            raise ValueError("provider_policy_changed")
        revision, prepared = account.prepare_version(call, timeout=timeout)
        if (prepared.model, revision) != (request["model"], request["revision"]):
            raise ValueError("provider_profile_changed")
        result = prepared.invoke()
        reply = {
            "call_id": call.call_id,
            "output": result.output,
            "usage": result.usage.model_dump(mode="json") if result.usage else None,
        }
    else:
        raise ValueError("invalid_provider_operation")
    stream.settimeout(3)
    stream.sendall(_frame(reply, RESPONSE_BYTES))


class SocketProvider:
    def __init__(self, socket_path: Path, key: bytes):
        self._socket, self._key = socket_path, key

    def _exchange(self, document: dict, timeout: float) -> dict:
        packet = _frame(document, REQUEST_BYTES)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(3)
            sock.connect(os.fspath(self._socket))
            sock.sendall(self._key + packet)
            return _read(sock, RESPONSE_BYTES, time.monotonic() + timeout)

    def _snapshot(self) -> tuple[str, int, str]:
        try:
            value = self._exchange({"op": "describe"}, 3)
            if (
                set(value) != {"model", "revision", "policy"}
                or not isinstance(value["policy"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", value["policy"])
                or not valid_model_id(value["model"])
                or type(value["revision"]) is not int
                or not 1 <= value["revision"] < 2**63
            ):
                raise ValueError
            return value["model"], value["revision"], value["policy"]
        except Exception:
            pass
        raise GatewayError(503, "account_model_unavailable")

    def describe(self) -> tuple[str, int]:
        model, revision, _ = self._snapshot()
        return model, revision

    def prepare_call(self, call: CallRequest, *, timeout: float) -> PreparedCall:
        if not _allowed(call):
            raise GatewayError(403, "model_operation_denied")
        model, revision, policy = self._snapshot()
        return PreparedCall(model, partial(self._generate, call, model, revision, policy, timeout))

    def _generate(
        self, call: CallRequest, model: str, revision: int, policy: str, timeout: float
    ) -> ProviderResult:
        try:
            reply = self._exchange(
                {
                    "op": "generate",
                    "call": call.model_dump(mode="json"),
                    "model": model,
                    "revision": revision,
                    "policy": policy,
                    "timeout": timeout,
                },
                timeout + 5,
            )
            if (
                set(reply) != {"call_id", "output", "usage"}
                or reply["call_id"] != call.call_id
                or not isinstance(reply["output"], dict)
            ):
                raise ValueError
            usage = LLMUsage.model_validate(reply["usage"]) if reply["usage"] is not None else None
            return ProviderResult(reply["output"], usage)
        except Exception:
            pass
        raise ProviderFailure()
