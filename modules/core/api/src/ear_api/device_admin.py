"""Managed administrator operations. Only sanitized public views cross either boundary."""

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from starlette.types import Receive, Scope, Send

from ear_api.boundary import response
from ear_api.client_support.devices import Exchange
from ear_api.models import load_json_object
from ear_api.upstream import GatewayError

SETTINGS = "/v1/admin/device-exchange/settings"
CHECK = "/v1/admin/device-exchange/check"
OPERATIONS = {
    ("GET", SETTINGS): "settings",
    ("PUT", SETTINGS): "configure",
    ("POST", CHECK): "check",
}
MAX_BYTES = 4096


def _url(value: object, *, allow_http: bool = False) -> bool:
    if not isinstance(value, str) or not value.isascii() or len(value) > 2048:
        return False
    if any(ord(ch) < 33 or ord(ch) == 127 or ch in "?#@\\%" for ch in value):
        return False
    try:
        url = urlsplit(value)
        return bool(
            url.scheme in ({"http", "https"} if allow_http else {"https"})
            and url.hostname
            and url.path in {"", "/"}
            and url.port != 0
        )
    except ValueError:
        return False


def _port(value: object) -> bool:
    return value is None or (type(value) is int and 1 <= value <= 65535)


def _revision(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**53


def input_ok(op: str, body: dict) -> bool:
    if op != "configure":
        return op in ("settings", "check") and not body
    if not _revision(body.get("revision")) or not {"revision"} < body.keys() <= {
        "revision",
        "relay",
        "allow_new_pairing",
    }:
        return False
    if "allow_new_pairing" in body and type(body["allow_new_pairing"]) is not bool:
        return False
    if "relay" not in body:
        return True
    relay = body["relay"]
    if not isinstance(relay, dict):
        return False
    keys = {"url", "quic_port", "token_action"}
    action = relay.get("token_action")
    if action == "replace":
        if not isinstance(relay.get("token"), str) or not relay["token"]:
            return False
        keys.add("token")
    return bool(
        relay.keys() == keys
        and action in ("replace", "keep", "clear")
        and _port(relay["quic_port"])
        and (
            _url(relay["url"])
            or (relay["url"] is None and relay["quic_port"] is None and action == "clear")
        )
    )


def _relay_view(view: object) -> bool:
    return (
        isinstance(view, dict)
        and view.keys() == {"url", "quic_port", "token_configured"}
        and (view["url"] is None or _url(view["url"], allow_http=True))
        and _port(view["quic_port"])
        and type(view["token_configured"]) is bool
    )


def output_ok(op: str, view: object) -> bool:
    if not isinstance(view, dict) or not _url(view.get("origin")):
        return False
    if op == "check":
        return (
            view.keys() == {"service", "origin", "relay", "admission", "end_to_end"}
            and view["service"] == "running"
            and view["relay"] in ("disabled", "tls_ok", "tcp_ok", "unreachable")
            and view["admission"] in ("unknown", "not_applicable")
            and view["end_to_end"] == "not_tested"
        )
    return (
        view.keys()
        == {
            "revision",
            "allow_new_pairing",
            "origin",
            "relay",
            "effective_relay",
            "restart_required",
        }
        and _revision(view["revision"])
        and type(view["allow_new_pairing"]) is bool
        and type(view["restart_required"]) is bool
        and _relay_view(view["relay"])
        and _relay_view(view["effective_relay"])
    )


async def invoke(exchange: Exchange, op: str, args: dict[str, Any]) -> dict:
    if op == "settings":
        return await exchange.get_admin_settings()
    if op == "configure":
        return await exchange.set_admin_settings(args)
    assert op == "check"
    return await exchange.check_admin_settings()


async def dispatch(
    exchange: Exchange,
    scope: Scope,
    receive: Receive,
    send: Send,
    *,
    public_origin: str,
    recheck: Callable[[], Awaitable[None]],
) -> None:
    op = OPERATIONS[scope["method"], scope["path"]]
    raw = scope["ear_api.body"]
    if scope.get("query_string") or len(raw) > MAX_BYTES:
        raise GatewayError(422, "invalid_request")
    if op == "settings":
        if raw:
            raise GatewayError(422, "invalid_request")
        args = {}
    else:
        if [v for k, v in scope["headers"] if k == b"content-type"] != [b"application/json"]:
            raise GatewayError(422, "invalid_request")
        args = load_json_object(raw, max_bytes=MAX_BYTES, authority=False)
    if not input_ok(op, args):
        raise GatewayError(422, "invalid_request")
    # A role can change while the browser is sending the body.
    await recheck()
    try:
        view = await invoke(exchange, op, args)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code in ("busy", "conflict"):
            raise GatewayError(409, code) from None
        if code == "invalid_request":
            raise GatewayError(422, code) from None
        raise GatewayError(503, "device_exchange_unavailable") from None
    if not output_ok(op, view):
        raise GatewayError(503, "device_exchange_unavailable")
    await response({**view, "public_origin": public_origin})(scope, receive, send)
