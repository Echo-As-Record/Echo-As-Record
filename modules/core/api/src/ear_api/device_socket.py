"""Private HTTP RPC between the authenticated API and a Unix-socket sidecar.

Only the API may hold the dedicated RPC bearer: it asserts the authenticated
account on behalf of the caller. Bind the sidecar to an owner-private 0600 Unix
socket in a trusted directory, never to a TCP listener or a public proxy.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import math
import os
import re
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import httpx
from ear_materials.originals import CHUNK_SIZE, OriginalRequest, validate_response
from pydantic import SecretStr
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ear_api import device_admin
from ear_api.client_support.devices import Exchange
from ear_api.models import load_json_object

_HOST = "ear-device-exchange.local"
_RETENTION = {"capture", "remove", "absent"}
_PATHS = {
    op: f"/device-rpc/v1/{op}"
    for op in (
        "invite",
        "redeem",
        "list",
        "materials",
        "originals",
        "revoke",
        "ready",
        *_RETENTION,
        *device_admin.OPERATIONS.values(),
    )
}
_MAX_REQUEST = 4096
_MAX_RESPONSE = 128 * 1024
_MAX_DEVICES = 512
_ACCOUNT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{24,128}")
_ENDPOINT = re.compile(r"[0-9a-f]{64}")
_DEVICE = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ERRORS = {
    "busy": 409,
    "conflict": 409,
    "forbidden": 403,
    "invalid_invitation": 403,
    "invalid_request": 422,
    "not_found": 404,
    "unavailable": 503,
}


class SocketExchangeError(RuntimeError):
    """A fixed local error code understood by device_http, not a remote message."""

    def __init__(self, code: str) -> None:
        self.code = code if code in _ERRORS else "unavailable"
        super().__init__(self.code)


def _authorization(bearer: str | SecretStr) -> bytes:
    token = bearer.get_secret_value() if isinstance(bearer, SecretStr) else bearer
    if not isinstance(token, str) or re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token) is None:
        raise ValueError("a dedicated device RPC bearer is required")
    return b"Bearer " + token.encode("ascii")


def _timeout(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or not 0 < value <= 60:
        raise ValueError("device RPC timeout must be between zero and 60 seconds")
    return value


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _name(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isprintable()
        and 1 <= len(value.strip()) <= 64
        and len(value) <= 64
    )


def _input_ok(op: str, args: dict[str, Any]) -> bool:
    if op == "ready":
        return not args
    if op in device_admin.OPERATIONS.values():
        return device_admin.input_ok(op, args)
    if op in _RETENTION:
        required = {"logical", "physical", "revision", "directory_id"}
        if op != "capture":
            required.add("proof")
        return (
            args.keys() == required
            and type(args["directory_id"]) is list
            and len(args["directory_id"]) == 2
            and all(type(v) is int and 0 <= v < 2**64 for v in args["directory_id"])
            and _matches(_ACCOUNT, args["logical"])
            and _matches(_ACCOUNT, args["physical"])
            and type(args["revision"]) is int
            and 0 < args["revision"] <= 2147483647
            and (op == "capture" or _matches(_ENDPOINT, args["proof"]))
        )
    if op == "invite":
        return (
            args.keys() in ({"account"}, {"account", "device_type"})
            and _matches(_ACCOUNT, args["account"])
            and args.get("device_type", "phone") in ("phone", "desktop")
        )
    if op == "redeem":
        return (
            args.keys() == {"token", "endpoint_id", "name"}
            and _matches(_TOKEN, args["token"])
            and _matches(_ENDPOINT, args["endpoint_id"])
            and _name(args["name"])
        )
    if op == "originals":
        if (
            args.keys() != {"account", "request"}
            or not _matches(_ACCOUNT, args["account"])
            or not isinstance(args["request"], dict)
        ):
            return False
        try:
            OriginalRequest.model_validate(args["request"], strict=True)
        except ValueError:
            return False
        return True
    if op == "materials":
        return (
            args.keys() == {"account", "before"}
            and _matches(_ACCOUNT, args["account"])
            and _cursor(args["before"])
        )
    keys = {"account", "device_id"} if op == "revoke" else {"account"}
    return (
        args.keys() == keys
        and _matches(_ACCOUNT, args["account"])
        and (op != "revoke" or _matches(_DEVICE, args["device_id"]))
    )


def _valid_time(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2**63 - 1


def _valid_link(value: object, prefix: str, limit: int) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(prefix)
        and len(prefix) < len(value) <= limit
        and value.isascii()
        and all(33 <= ord(ch) <= 126 for ch in value)
    )


def _cursor(value: object) -> bool:
    return value is None or (type(value) is int and 0 < value < 2**53)


_RECEIPT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


def _material_row(row: object) -> bool:
    return (
        isinstance(row, dict)
        and row.keys() == {"id", "kind", "media_type", "captured_at", "ended_at", "size", "state"}
        and _matches(_RECEIPT, row["id"])
        and (row["kind"], row["media_type"])
        in (
            ("recording_audio", "audio/mp4"),
            ("recording_audio", "audio/wav"),
            ("recording_context", "application/gzip"),
        )
        and _matches(_UTC, row["captured_at"])
        and (row["ended_at"] is None or _matches(_UTC, row["ended_at"]))
        and type(row["size"]) is int
        and 0 < row["size"] <= 512 << 20
        and row["state"] in ("accepted", "dispatched", "rejected")
    )


def _output_ok(op: str, result: object) -> bool:
    if op == "ready":
        return isinstance(result, dict) and result.keys() == {"ready"} and result["ready"] is True
    if op in device_admin.OPERATIONS.values():
        return device_admin.output_ok(op, result)
    if not isinstance(result, dict):
        return False
    if op == "capture":
        return result.keys() == {"proof"} and _matches(_ENDPOINT, result["proof"])
    if op == "remove":
        return result.keys() == {"removed"} and result["removed"] is True
    if op == "absent":
        return result.keys() == {"absent"} and type(result["absent"]) is bool
    if op == "invite":
        return (
            result.keys() == {"link", "expires_at"}
            and _valid_link(result["link"], "ear-device-pair:?", 2048)
            and _valid_time(result["expires_at"])
        )
    if op == "redeem":
        return (
            result.keys() == {"invite", "device_id"}
            and _valid_link(result["invite"], "earlink-pair:", 4096)
            and _matches(_DEVICE, result["device_id"])
        )
    if op == "revoke":
        return result.keys() == {"revoked"} and type(result["revoked"]) is bool
    if op == "materials":
        return (
            result.keys() == {"items", "next_before"}
            and isinstance(result["items"], list)
            and len(result["items"]) <= 25
            and _cursor(result["next_before"])
            and all(map(_material_row, result["items"]))
        )
    rows = result.get("devices")
    return (
        result.keys() == {"devices"}
        and isinstance(rows, list)
        and len(rows) <= _MAX_DEVICES
        and all(
            isinstance(row, dict)
            and row.keys() - {"device_type"} == {"device_id", "endpoint_id", "name", "paired_at"}
            and row.get("device_type", "phone") in ("phone", "desktop")
            and _matches(_DEVICE, row["device_id"])
            and _matches(_ENDPOINT, row["endpoint_id"])
            and _name(row["name"])
            and _valid_time(row["paired_at"])
            for row in rows
        )
    )


def _checked_result(op: str, args: dict[str, Any], result: dict) -> dict:
    if op == "originals":
        request = OriginalRequest.model_validate(args["request"], strict=True)
        return validate_response(request, result)
    if not _output_ok(op, result):
        raise SocketExchangeError("unavailable")
    return result


class SocketExchange(Exchange):
    """Linux UDS proxy. Each request pins the verified inode, with no fallback or retry."""

    def __init__(
        self,
        socket_path: str | Path,
        *,
        bearer: str | SecretStr,
        expected_uid: int | None = None,
        timeout: float = 5.0,
    ) -> None:
        self._path = Path(socket_path)
        if not self._path.is_absolute() or ".." in self._path.parts:
            raise ValueError("device RPC socket requires an absolute path")
        if expected_uid is not None and (type(expected_uid) is not int or expected_uid < 0):
            raise ValueError("invalid device RPC socket owner")
        self._uid = os.geteuid() if expected_uid is None else expected_uid
        self._authorization = _authorization(bearer)
        self._timeout = _timeout(timeout)
        self._started = False

    async def start(self) -> None:
        self._started = True

    async def close(self) -> None:
        self._started = False

    async def create_invitation(self, account: str, *, device_type: str = "phone") -> dict:
        args = {"account": account}
        if device_type != "phone":
            args["device_type"] = device_type
        return await self._request("invite", args)

    async def redeem(self, token: str, endpoint_id: str, name: str) -> dict:
        return await self._request(
            "redeem", {"token": token, "endpoint_id": endpoint_id, "name": name}
        )

    async def list_devices(self, account: str) -> list[dict]:
        result = await self._request("list", {"account": account})
        return cast(list[dict], result["devices"])

    async def list_materials(self, account: str, before: int | None) -> dict:
        return await self._request("materials", {"account": account, "before": before})

    async def originals(self, account: str, request: OriginalRequest) -> dict:
        if not isinstance(request, OriginalRequest):
            raise SocketExchangeError("invalid_request")
        return await self._request(
            "originals",
            {"account": account, "request": request.model_dump(mode="json", exclude_none=True)},
        )

    async def revoke(self, account: str, device_id: str) -> bool:
        result = await self._request("revoke", {"account": account, "device_id": device_id})
        return cast(bool, result["revoked"])

    async def get_admin_settings(self) -> dict:
        return await self._request("settings", {})

    async def set_admin_settings(self, body: dict) -> dict:
        return await self._request("configure", body)

    async def require_ready(self) -> None:
        await self._request("ready", {})

    async def check_admin_settings(self) -> dict:
        return await self._request("check", {})

    async def _request(self, op: str, args: dict[str, Any]) -> dict:
        if not _input_ok(op, args):
            raise SocketExchangeError("invalid_request")
        if not self._started or not hasattr(os, "O_PATH"):
            raise SocketExchangeError("unavailable")
        try:
            return await self._exchange(op, args)
        except (OSError, httpx.HTTPError, TimeoutError, ValueError, RecursionError):
            raise SocketExchangeError("unavailable") from None

    async def _exchange(self, op: str, args: dict[str, Any]) -> dict:
        fd = os.open(self._path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISSOCK(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != self._uid
                or info.st_nlink != 1
            ):
                raise SocketExchangeError("unavailable")
            transport = httpx.AsyncHTTPTransport(
                uds=f"/proc/self/fd/{fd}", retries=0, trust_env=False
            )
            async with (
                asyncio.timeout(self._timeout),
                httpx.AsyncClient(
                    transport=transport,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=self._timeout,
                ) as client,
                client.stream(
                    "POST",
                    f"http://{_HOST}{_PATHS[op]}",
                    json=args,
                    headers={
                        "authorization": self._authorization.decode("ascii"),
                        "accept-encoding": "identity",
                    },
                ) as response,
            ):
                count = _content_length(response.headers.get_list("content-length"), _MAX_RESPONSE)
                if (
                    count is None
                    or response.headers.get_list("content-type") != ["application/json"]
                    or response.headers.get_list("content-encoding")
                    or response.headers.get_list("transfer-encoding")
                ):
                    raise SocketExchangeError("unavailable")
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > count:
                        raise SocketExchangeError("unavailable")
                    data.extend(chunk)
                if len(data) != count:
                    raise SocketExchangeError("unavailable")
                # A 64 KiB chunk is larger than the ordinary JSON string limit after
                # base64 encoding. No other operation or error gets a wider bound.
                chunk_reply = (
                    op == "originals"
                    and args["request"]["op"] == "chunk"
                    and response.status_code == 200
                )
                result = load_json_object(
                    data,
                    max_bytes=_MAX_RESPONSE,
                    authority=True,
                    max_text_length=4 * ((CHUNK_SIZE + 2) // 3) if chunk_reply else 8192,
                )
                if response.status_code != 200:
                    code = result.get("code")
                    if (
                        result.keys() == {"code"}
                        and isinstance(code, str)
                        and _ERRORS.get(code) == response.status_code
                    ):
                        raise SocketExchangeError(code)
                    raise SocketExchangeError("unavailable")
                return _checked_result(op, args, result)
        finally:
            os.close(fd)


def _content_length(values: list[str], limit: int) -> int | None:
    if len(values) != 1 or re.fullmatch(r"[1-9][0-9]{0,5}", values[0]) is None:
        return None
    length = int(values[0])
    return length if length <= limit else None


async def _invoke(exchange: Exchange, op: str, args: dict[str, Any]) -> dict:
    if op in device_admin.OPERATIONS.values():
        return await device_admin.invoke(exchange, op, args)
    if op == "invite":
        return await exchange.create_invitation(
            args["account"], device_type=args.get("device_type", "phone")
        )
    if op == "redeem":
        return await exchange.redeem(args["token"], args["endpoint_id"], args["name"])
    if op == "revoke":
        return {"revoked": await exchange.revoke(args["account"], args["device_id"])}
    if op == "originals":
        return await exchange.originals(
            args["account"], OriginalRequest.model_validate(args["request"], strict=True)
        )
    if op == "materials":
        return await exchange.list_materials(args["account"], args["before"])
    return {"devices": await exchange.list_devices(args["account"])}


def _response(status: int, payload: dict) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers={"cache-control": "no-store"})


def socket_app(
    exchange: Exchange,
    *,
    bearer: str | SecretStr,
    timeout: float = 5.0,
    listener_ready: Callable[[], bool] | None = None,
    retention: Callable[..., Awaitable[dict]] | None = None,
    drain_retention: Callable[[], Awaitable[None]] | None = None,
) -> ASGIApp:
    """Build an ASGI app for a deployment-provided AF_UNIX FD; no listener is opened here."""
    auth = _authorization(bearer)
    limit = _timeout(timeout)
    routes = {path: op for op, path in _PATHS.items()}
    slots = asyncio.Semaphore(8)
    started = False

    async def run_lifespan(receive: Receive, send: Send) -> None:
        nonlocal started
        if (await receive())["type"] != "lifespan.startup":
            return
        try:
            await exchange.start()
        except Exception:
            with contextlib.suppress(Exception):
                await exchange.close()
            await send(
                {"type": "lifespan.startup.failed", "message": "device exchange unavailable"}
            )
            return
        started = True
        try:
            await send({"type": "lifespan.startup.complete"})
            await receive()
        finally:
            started = False
            try:
                if drain_retention is not None:
                    await drain_retention()
                await exchange.close()
            except Exception:
                await send(
                    {"type": "lifespan.shutdown.failed", "message": "device exchange close failed"}
                )
            else:
                await send({"type": "lifespan.shutdown.complete"})

    async def request(scope: Scope, receive: Receive, op: str) -> JSONResponse:
        req = Request(scope, receive)
        if (
            req.headers.getlist("content-type") != ["application/json"]
            or req.headers.getlist("content-encoding")
            or req.headers.getlist("transfer-encoding")
        ):
            return _response(422, {"code": "invalid_request"})
        count = _content_length(req.headers.getlist("content-length"), _MAX_REQUEST)
        if count is None:
            return _response(422, {"code": "invalid_request"})
        async with asyncio.timeout(limit):
            body = bytearray()
            async for chunk in req.stream():
                if len(body) + len(chunk) > count:
                    return _response(422, {"code": "invalid_request"})
                body.extend(chunk)
            if len(body) != count:
                return _response(422, {"code": "invalid_request"})
            try:
                args = load_json_object(body, max_bytes=_MAX_REQUEST, authority=False)
            except (ValueError, RecursionError):
                return _response(422, {"code": "invalid_request"})
            if not _input_ok(op, args):
                return _response(422, {"code": "invalid_request"})
            if op == "ready":
                if listener_ready is None or not listener_ready():
                    return _response(503, {"code": "unavailable"})
                result = {"ready": True}
            elif op in _RETENTION:
                if retention is None:
                    return _response(503, {"code": "unavailable"})
                result = await retention(action=op, **args)
            else:
                result = await _invoke(exchange, op, args)
            result = _checked_result(op, args, result)
            result_response = _response(200, result)
            if len(result_response.body) > _MAX_RESPONSE:
                return _response(503, {"code": "unavailable"})
            return result_response

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await run_lifespan(receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        addr = scope.get("server")
        path = scope["path"]
        op = routes.get(path)
        headers = scope.get("headers", ())
        auth_headers = [v for k, v in headers if k == b"authorization"]
        hosts = [v for k, v in headers if k == b"host"]
        # Uvicorn uses (path, None) or None on AF_UNIX and a port tuple on TCP.
        if (
            scope.get("client") is not None
            or (addr is not None and addr[1] is not None)
            or op is None
            or scope["method"] != "POST"
            or scope.get("root_path")
            or scope.get("query_string")
            or scope.get("raw_path", path.encode()) != path.encode()
            or hosts != [_HOST.encode("ascii")]
        ):
            reply = _response(404, {"code": "not_found"})
        elif len(headers) > 24 or sum(len(k) + len(v) for k, v in headers) > 4096:
            reply = _response(431, {"code": "invalid_request"})
        elif len(auth_headers) != 1 or not hmac.compare_digest(auth, auth_headers[0]):
            reply = _response(401, {"code": "forbidden"})
        elif not started:
            reply = _response(503, {"code": "unavailable"})
        elif slots.locked():
            reply = _response(409, {"code": "busy"})
        else:
            async with slots:
                try:
                    reply = await request(scope, receive, op)
                except ClientDisconnect:
                    return
                except Exception as exc:
                    code = getattr(exc, "code", None)
                    if not isinstance(code, str) or code not in _ERRORS:
                        code = "unavailable"
                    reply = _response(_ERRORS[code], {"code": code})
        await reply(scope, receive, send)

    return app
