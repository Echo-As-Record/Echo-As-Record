"""Operator settings in the exchange's locked private profile, not in device commands."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import ssl
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ear_device_exchange.registry import ExchangeError, Registry

_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_TOKEN = re.compile(r"[!-~]{1,2048}")


def relay_origin(value: object, *, legacy_http: bool = False) -> str:
    """Accept a bare ASCII authority, never a URL carrying credentials or a path."""
    if not isinstance(value, str) or not 1 <= len(value) <= 512 or not value.isascii():
        raise ExchangeError("invalid_request")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
        if not host or not (port is None or 1 <= port <= 65535):
            raise ValueError
        if ":" in host:
            ipaddress.IPv6Address(host)
            host = f"[{host}]"
        elif len(host) > 253 or not all(_HOST.fullmatch(label) for label in host.split(".")):
            raise ValueError
        if parts.scheme not in ({"http", "https"} if legacy_http else {"https"}):
            raise ValueError
        origin = f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")
        if "%" in host or value.lower() not in (origin, origin + "/"):
            raise ValueError
    except ValueError:
        raise ExchangeError("invalid_request") from None
    return origin


@dataclass(frozen=True, slots=True)
class Relay:
    url: str | None
    port: int | None
    token: str | None = field(repr=False)

    def public(self) -> dict:
        # Old host configuration may have a relay path. Never project paths, URL
        # credentials or other private deployment details into an HTTP-facing result.
        url = None
        if self.url:
            parsed = urlsplit(self.url)
            try:
                url = relay_origin(f"{parsed.scheme}://{parsed.netloc}", legacy_http=True)
            except ExchangeError:
                raise ExchangeError("unavailable") from None
        return {"url": url, "quic_port": self.port, "token_configured": self.token is not None}

    def updated(self, body: object) -> Relay:
        if not isinstance(body, dict) or set(body) not in (
            {"url", "quic_port", "token_action"},
            {"url", "quic_port", "token_action", "token"},
        ):
            raise ExchangeError("invalid_request")
        action, url, port = body["token_action"], body["url"], body["quic_port"]
        if action not in ("keep", "clear", "replace") or ("token" in body) != (action == "replace"):
            raise ExchangeError("invalid_request")
        if url is None:
            if port is not None or action != "clear":
                raise ExchangeError("invalid_request")
            return Relay(None, None, None)
        url = relay_origin(url)
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ExchangeError("invalid_request")
        token = None
        if action == "keep" and self.token is not None:
            # Never redirect a previously configured credential, including on a port change.
            if not self.url or relay_origin(self.url, legacy_http=True) != url or port != self.port:
                raise ExchangeError("invalid_request")
            token = self.token
        elif action == "replace":
            token = body["token"]
            if not isinstance(token, str) or not _TOKEN.fullmatch(token):
                raise ExchangeError("invalid_request")
        return Relay(url, port, token)


@dataclass(frozen=True, slots=True)
class Settings:
    revision: int = 0
    allow_new_pairing: bool = True
    # None inherits the deployment settings; Relay(None, None, None) explicitly disables relay.
    override: Relay | None = None
    token_ref: str | None = None

    @classmethod
    def load(cls, registry: Registry, deployment: Relay) -> Settings:
        with registry.connect() as db:
            row = db.execute(
                "SELECT revision,pairing,override,url,port,token_ref,s.token "
                "FROM exchange_admin_v1 LEFT JOIN exchange_secret_v1 s ON token_ref=s.ref "
                "WHERE id=1"
            ).fetchone()
        if row is None:
            raise ExchangeError("unavailable")
        revision, pairing, override, url, port, ref, token = row
        if (
            type(revision) is not int
            or revision < 0
            or pairing not in (0, 1)
            or override not in (0, 1)
        ):
            raise ExchangeError("unavailable")
        try:
            if not override and any(v is not None for v in (url, port, ref)):
                raise ExchangeError("invalid_request")
            if ref not in (None, "operator", "deployment") or (ref == "operator" and not token):
                raise ExchangeError("invalid_request")
            if ref is not None and url is None:
                raise ExchangeError("invalid_request")
            relay = None
            if override:
                relay = Relay(None, None, None).updated(
                    {
                        "url": url,
                        "quic_port": port,
                        "token_action": "clear",
                    }
                )
                if ref == "deployment":
                    # Deployment credentials are never copied to SQLite. A later host change
                    # must not send a *different destination's* deployment token to this override.
                    if (
                        deployment.url
                        and relay_origin(deployment.url, legacy_http=True) == relay.url
                        and deployment.port == relay.port
                    ):
                        relay = Relay(relay.url, relay.port, deployment.token)
                elif ref == "operator":
                    relay = relay.updated(
                        {"url": url, "quic_port": port, "token_action": "replace", "token": token}
                    )
        except ExchangeError:
            raise ExchangeError("unavailable") from None
        return cls(revision, bool(pairing), relay, ref)

    def update(self, body: dict, registry: Registry, deployment: Relay) -> Settings:
        if (
            not isinstance(body, dict)
            or "revision" not in body
            or len(body) < 2
            or not set(body) <= {"revision", "allow_new_pairing", "relay"}
            or type(body["revision"]) is not int
            or body["revision"] < 0
        ):
            raise ExchangeError("invalid_request")
        if self.revision != body["revision"]:
            raise ExchangeError("conflict")
        pairing = body.get("allow_new_pairing", self.allow_new_pairing)
        if type(pairing) is not bool:
            raise ExchangeError("invalid_request")
        override, ref = self.override, self.token_ref
        if "relay" in body:
            override = (self.override or deployment).updated(body["relay"])
            if override.token is None:
                ref = None
            elif body["relay"]["token_action"] == "replace":
                ref = "operator"
            elif self.override is None:
                ref = "deployment"
        new = Settings(self.revision + 1, pairing, override, ref)
        with registry.connect() as db, db:
            db.execute("PRAGMA secure_delete=ON")
            cursor = db.execute(
                "UPDATE exchange_admin_v1 SET revision=?,pairing=?,override=?,url=?,port=?,"
                "token_ref=? WHERE id=1 AND revision=?",
                (
                    new.revision,
                    pairing,
                    override is not None,
                    override.url if override else None,
                    override.port if override else None,
                    ref,
                    self.revision,
                ),
            )
            if cursor.rowcount != 1:
                raise ExchangeError("conflict")
            if "relay" in body:
                if ref == "operator" and body["relay"]["token_action"] == "replace":
                    db.execute(
                        "INSERT OR REPLACE INTO exchange_secret_v1 VALUES ('operator', ?)",
                        (new.override.token if new.override else None,),
                    )
                elif ref != "operator":
                    db.execute("DELETE FROM exchange_secret_v1 WHERE ref='operator'")
        return new


async def check_relay(effective: Relay) -> str:
    if effective.url is None:
        return "disabled"
    # Transport check of *only* the running relay authority. No HTTP request, token,
    # redirects, proxies, admission requests or caller-supplied probe target.
    parsed = urlsplit(effective.url)
    tls = parsed.scheme == "https"
    writer = None
    try:
        async with asyncio.timeout(3):
            _, writer = await asyncio.open_connection(
                parsed.hostname,
                parsed.port or (443 if tls else 80),
                ssl=ssl.create_default_context() if tls else None,
            )
            return "tls_ok" if tls else "tcp_ok"
    except (OSError, TimeoutError, ValueError):
        return "unreachable"
    finally:
        if writer is not None:
            writer.close()
            # No application data to flush. Do not extend the diagnostic deadline for close_notify.
            writer.transport.abort()
