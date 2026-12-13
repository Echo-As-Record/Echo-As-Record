"""HTTP control plane for the optional EarLink device exchange."""

from __future__ import annotations

import re
from importlib import import_module
from typing import Protocol

from ear_materials.originals import OriginalRequest
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from ear_api.models import load_json_object

DEVICES = "/v1/devices"
INVITATIONS = f"{DEVICES}/invitations"
REDEEM = f"{DEVICES}/redeem"
_DEVICE_PATH = re.compile(rf"{DEVICES}/([A-Za-z0-9_-]{{1,128}})")


class Exchange(Protocol):
    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def create_invitation(self, account: str, *, device_type: str = "phone") -> dict: ...
    async def redeem(self, token: str, endpoint_id: str, name: str) -> dict: ...
    async def list_devices(self, account: str) -> list[dict]: ...
    async def list_materials(self, account: str, before: int | None) -> dict: ...
    async def originals(self, account: str, request: OriginalRequest) -> dict: ...
    async def revoke(self, account: str, device_id: str) -> bool: ...
    async def get_admin_settings(self) -> dict: ...
    async def set_admin_settings(self, body: dict) -> dict: ...
    async def check_admin_settings(self) -> dict: ...


def handles(method: str, path: str) -> bool:
    return (
        (method == "GET" and path == DEVICES)
        or (method == "POST" and path in {INVITATIONS, REDEEM})
        or (method == "DELETE" and _DEVICE_PATH.fullmatch(path) is not None)
    )


class BadBody(ValueError):
    pass


async def _body(request: Request, *, optional: bool = False) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 4096:
            raise BadBody
        raw.extend(chunk)
    if optional and not raw:
        return {}
    types = request.headers.getlist("content-type")
    if len(types) != 1 or types[0].split(";", 1)[0].strip() != "application/json":
        raise BadBody
    try:
        return load_json_object(raw, max_bytes=4096, authority=False)
    except (ValueError, RecursionError) as exc:
        raise BadBody from exc


async def _redeem_body(request: Request) -> tuple[str, str, str]:
    value = await _body(request)
    if value.keys() != {"token", "endpoint_id", "name"}:
        raise BadBody
    token, endpoint, name = (value[key] for key in ("token", "endpoint_id", "name"))
    if (
        not isinstance(token, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", token)
        or not isinstance(endpoint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", endpoint)
        or not isinstance(name, str)
        or not 1 <= len(name.strip()) <= 64
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
    ):
        raise BadBody
    return token, endpoint, name.strip()


async def dispatch(
    exchange: Exchange, scope: Scope, receive: Receive, send: Send, *, account: str | None
) -> None:
    method, path = scope["method"], scope["path"]
    status = 200
    try:
        if method == "POST" and path == REDEEM:
            result = await exchange.redeem(*await _redeem_body(Request(scope, receive)))
        elif account is None:
            status, result = 401, {"code": "unauthenticated"}
        elif method == "GET" and path == DEVICES:
            result = {"devices": await exchange.list_devices(account)}
        elif method == "POST" and path == INVITATIONS:
            if scope.get("query_string"):
                raise BadBody
            value = await _body(Request(scope, receive), optional=True)
            device_type = value.get("device_type", "phone")
            if value.keys() - {"device_type"} or device_type not in ("phone", "desktop"):
                raise BadBody
            qr = import_module("qrcode").QRCode(border=4)
            result = await exchange.create_invitation(account, device_type=device_type)
            qr.add_data(result["link"])
            result = {
                **result,
                "qr": ["".join("1" if bit else "0" for bit in row) for row in qr.get_matrix()],
            }
            status = 201
        elif method == "DELETE" and (match := _DEVICE_PATH.fullmatch(path)):
            if await exchange.revoke(account, match[1]):
                result = {"revoked": True}
            else:
                status, result = 404, {"code": "not_found"}
        else:
            status, result = 404, {"code": "not_found"}
    except ClientDisconnect:
        return
    except BadBody:
        status, result = 422, {"code": "invalid_request"}
    except Exception as exc:
        # This optional feature never exposes tokens or SDK exceptions in a response.
        code = getattr(exc, "code", None)
        status = (
            {
                "busy": 409,
                "forbidden": 403,
                "invalid_invitation": 403,
                "invalid_request": 422,
                "not_found": 404,
                "unavailable": 503,
            }.get(code, 503)
            if isinstance(code, str)
            else 503
        )
        result = {"code": code if status != 503 else "device_exchange_unavailable"}
    response = JSONResponse(result, status_code=status, headers={"Cache-Control": "no-store"})
    await response(scope, receive, send)
