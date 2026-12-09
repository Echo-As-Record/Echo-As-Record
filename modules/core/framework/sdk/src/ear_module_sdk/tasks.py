"""Task-only client for the API owner's remote interaction queue."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from contextlib import closing
from typing import Any

import httpx

from ear_module_sdk.interactions import (
    _MAX_REVISION,
    _MAX_SETTINGS,
    _MAX_TASK_JSON,
    InteractionCapacity,
    _encode_object,
    _validate_request_id,
)
from ear_module_sdk.task_settings import TaskSettings

_LABEL = r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?"
_AUTHORITY = rf"(?:{_LABEL}(?:\.{_LABEL})*\.?|\[[0-9A-Fa-f:.]+\])(?::([0-9]{{1,5}}))?"
_ORIGIN = re.compile(r"https?://(" + _AUTHORITY + r")/?")
_HOST = re.compile(_AUTHORITY)
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_CLAIM_ID = re.compile(r"[0-9a-f]{64}")
_JSON_TYPE = re.compile(r'application/json(?:;\s*charset=(?:utf-8|"utf-8"))?', re.IGNORECASE)
_CLAIM = "/v1/module-tasks/claim"
_COMPLETE = "/v1/module-tasks/complete"
_CLAIM_BYTES = _MAX_SETTINGS + _MAX_TASK_JSON + 1024
_COMPLETE_BYTES = _MAX_TASK_JSON + 1024
_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=2.0)
_RESPONSE_SECONDS = 10.0


class ModuleTaskError(RuntimeError):
    """A task request failed; no credentials, response text, or input are exposed."""

    def __init__(self, code: str, *, status_code: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status_code = status_code


class ModuleTaskCompletionUnknown(ModuleTaskError):
    """The handler ran, but its completion was not confirmed. Do not execute it again."""

    def __init__(self, request_id: str, *, status_code: int | None = None) -> None:
        super().__init__("completion_unknown", status_code=status_code)
        self.request_id = request_id


def _task_origin(url: str, host: str) -> httpx.URL:
    origin = _ORIGIN.fullmatch(url) if isinstance(url, str) and len(url) <= 270 else None
    presentation = _HOST.fullmatch(host) if isinstance(host, str) and len(host) <= 259 else None
    if origin is None or presentation is None:
        raise ValueError("invalid task client URL or Host")
    if any(
        port is not None and not 1 <= int(port) <= 65535 for port in (origin[2], presentation[1])
    ):
        raise ValueError("invalid task client URL or Host")
    try:
        # Check bracketed IPv6 syntax for both addresses. Preserve Host exactly as configured.
        httpx.URL("http://" + host)
        return httpx.URL(url)
    except (ValueError, httpx.InvalidURL):
        pass
    raise ValueError("invalid task client URL or Host")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _read_response(response: httpx.Response, limit: int, deadline: float) -> Any:
    content_type = response.headers.get("Content-Type", "")
    encodings = response.headers.get_list("Content-Encoding")
    if not _JSON_TYPE.fullmatch(content_type) or encodings not in ([], ["identity"]):
        raise ValueError("unexpected content type or encoding")
    length_header = response.headers.get("Content-Length")
    length = None
    if length_header is not None:
        if not re.fullmatch(r"[0-9]{1,6}", length_header) or int(length_header) > limit:
            raise ValueError("invalid content length")
        length = int(length_header)
    body = bytearray()
    # The transport streams raw bytes; do not let a server select a decompressor.
    for chunk in response.iter_raw():
        if len(body) + len(chunk) > limit:
            raise ValueError("response too large")
        if time.monotonic() >= deadline:
            raise TimeoutError("task HTTP deadline exceeded")
        body.extend(chunk)
    if time.monotonic() >= deadline:
        raise TimeoutError("task HTTP deadline exceeded")
    if length is not None and len(body) != length:
        raise ValueError("incorrect content length")
    return json.loads(
        body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
    )


def _validate_claim(claim: Any) -> None:
    if type(claim) is not dict or claim.keys() != {"request_id", "claim_id", "payload", "settings"}:
        raise ValueError("invalid claim")
    _validate_request_id(claim["request_id"])
    if type(claim["claim_id"]) is not str or not _CLAIM_ID.fullmatch(claim["claim_id"]):
        raise ValueError("invalid claim ID")
    _encode_object(claim["payload"], _MAX_TASK_JSON)
    settings = claim["settings"]
    if (
        type(settings) is not dict
        or settings.keys() != {"revision", "values"}
        or type(settings["revision"]) is not int
        or not 1 <= settings["revision"] <= _MAX_REVISION
    ):
        raise ValueError("invalid settings snapshot")
    _encode_object(settings["values"], _MAX_SETTINGS)


def _validate_completion(reply: Any, request_id: str, result: str | None) -> None:
    if type(reply) is not dict or reply.get("request_id") != request_id:
        raise ValueError("invalid completion")
    if result is None:
        if reply.keys() != {"request_id", "state"} or reply["state"] != "blocked":
            raise ValueError("invalid blocked completion")
    elif (
        reply.keys() != {"request_id", "state", "result"}
        or reply["state"] != "succeeded"
        or _encode_object(reply["result"], _MAX_TASK_JSON) != result
    ):
        raise ValueError("invalid successful completion")


class ModuleTaskClient:
    """Task settings, claim and completion; the API binds the bearer to an account and module."""

    def __init__(self, url: str, token: str, host: str) -> None:
        self._origin = _task_origin(url, host)
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise ValueError("invalid task client bearer token")
        self._token = token
        self._headers = {
            "Host": host,
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        # A bare transport has no redirect, cookie, netrc, or proxy machinery. It
        # also does not inherit trust-store configuration from the environment.
        self._transport = httpx.HTTPTransport(retries=0, trust_env=False)
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._transport.close()

    def task_settings(self) -> TaskSettings:
        """Managed callers only: call once per task, never to refresh an in-flight claim."""
        data = self._request("GET", "/v1/module-tasks/settings", b"", 128 * 1024)
        try:
            return TaskSettings.from_claim(data)
        except ValueError:
            raise ModuleTaskError("module_caller_invalid_response") from None

    def _post(self, path: str, body: bytes, response_limit: int) -> Any:
        return self._request("POST", path, body, response_limit)

    def _request(self, method: str, path: str, body: bytes, response_limit: int) -> Any:
        if self._closed:
            raise ModuleTaskError("module_caller_closed")
        request = httpx.Request(
            method,
            self._origin.copy_with(path=path),
            content=body,
            headers=self._headers,
            extensions={"timeout": _TIMEOUT.as_dict()},
        )
        deadline = time.monotonic() + _RESPONSE_SECONDS
        try:
            with closing(self._transport.handle_request(request)) as response:
                if response.status_code != 200:
                    raise ModuleTaskError(
                        "module_caller_http_error", status_code=response.status_code
                    )
                return _read_response(response, response_limit, deadline)
        except (httpx.HTTPError, OSError):
            error = ModuleTaskError("module_caller_transport_error")
        except (ValueError, RecursionError):
            error = ModuleTaskError("module_caller_invalid_response")
        # Do not retain a transport/decoder exception containing headers or JSON.
        raise error

    def run_once(
        self, handler: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Run one claimed task, or return None if idle/busy; never retry execution."""
        if not callable(handler):
            raise ValueError("handler must be callable")
        claim = self._post(_CLAIM, b"{}", _CLAIM_BYTES)
        if claim is None:
            return None
        try:
            _validate_claim(claim)
        except (ValueError, InteractionCapacity):
            pass
        else:
            return self._run_claim(claim, handler)
        raise ModuleTaskError("module_caller_invalid_response")

    def _run_claim(
        self,
        claim: dict[str, Any],
        handler: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        request_id, claim_id = claim["request_id"], claim["claim_id"]
        try:
            result = _encode_object(
                handler(request_id, claim["payload"], claim["settings"]), _MAX_TASK_JSON
            )
            if self._token in result or claim_id in result:
                result = None
        except Exception:
            # Handler failures and invalid results block the job without exposing details.
            result = None

        # The two IDs were validated above; result is already bounded, canonical JSON.
        body = (
            f'{{"request_id":"{request_id}","claim_id":"{claim_id}",'
            f'"result":{result if result is not None else "null"}}}'
        ).encode()
        try:
            reply = self._post(_COMPLETE, body, _COMPLETE_BYTES)
            _validate_completion(reply, request_id, result)
            return reply
        except ModuleTaskError as exc:
            status = exc.status_code
        except (ValueError, InteractionCapacity):
            status = None
        # One complete attempt only. Never claim again to resolve an in-flight result.
        raise ModuleTaskCompletionUnknown(request_id, status_code=status)
