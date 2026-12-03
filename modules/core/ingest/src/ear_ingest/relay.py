"""Ciphertext-only HTTP ingress for a paired Mac. The inner requests use the ingest API."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, closing
from typing import BinaryIO, cast

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

from ear_ingest import material_http
from ear_ingest.pairing import Pairing

CHUNK = 65536
LABEL = b"ear-relay-v1/"


def derive(secret: str, direction: str, ticket: str) -> bytes:
    return hmac.digest(
        secret.encode(), LABEL + direction.encode() + b"/" + ticket.encode(), "sha256"
    )


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


class _UploadBudget:
    """Classify authenticated metadata before spooling either bounded upload."""

    def __init__(
        self,
        request: Request,
        device: str,
        secret: str,
        material: material_http.MaterialHTTP | None,
        native_limit: int | None,
        native_allowed: bool,
    ):
        self.request = request
        self.device = device
        self.secret = secret
        self.material = material
        self.native_limit = native_limit
        self.native_allowed = native_allowed
        self.prefix: bytearray | None = bytearray()
        self.headers: dict[str, str] = {}
        self.method = ""
        self.path = ""
        self.upload: material_http.Upload | None = None
        self.body_bytes = 0

    async def payload(self, frame: bytes, wire_bytes: int, deadline: asyncio.Timeout) -> bytes:
        if self.prefix is not None:
            head, newline, rest = frame.partition(b"\n")
            if len(self.prefix) + len(head) >= 8192:
                raise ValueError
            self.prefix.extend(head)
            if not newline:
                return b""
            meta = json.loads(self.prefix)
            if not isinstance(meta, dict) or meta.get("device") != self.device:
                raise ValueError
            self.method, self.path = meta["method"], meta["path"]
            route = (self.method, self.path)
            if route == ("POST", material_http.PATH):
                await self.material_preflight(self.prefix)
                self.native_limit = None  # Recording-specific scope is not material policy.
            else:
                self.headers = self.legacy_headers(meta)
                deadline.reschedule(None)  # Keep the existing legacy body timeout policy.
                if route != ("POST", "/api/v1/record"):
                    self.native_limit = None
                elif self.native_limit is not None and not self.native_allowed:
                    raise HTTPException(403, "Device is not enabled for native recording uploads")
            self.prefix = None
            frame = rest
        if self.upload is None and self.native_limit is None:
            return frame
        self.body_bytes += len(frame)
        if self.upload is not None:
            self.upload.check_size(self.body_bytes)
            if wire_bytes > 2 * self.upload.limit + 16384:
                raise HTTPException(413, "Material relay request too large")
        if self.native_limit is not None and (
            self.body_bytes > self.native_limit or wire_bytes > 2 * self.native_limit + 16384
        ):
            raise HTTPException(413, "Native recording request too large")
        return frame

    async def material_preflight(self, raw_meta: bytearray) -> None:
        if self.request.headers.getlist("x-ear-invite-id"):
            raise HTTPException(403, "Material upload requires a paired device")
        if self.material is None:
            raise HTTPException(404)
        if (
            len(self.request.headers.getlist("x-device-id")) != 1
            or len(self.request.headers.getlist("x-ear-request")) != 1
        ):
            raise ValueError
        # Only the new route requires unique JSON keys and a closed, case-sensitive allowlist.
        meta = json.loads(raw_meta.decode("utf-8"), object_pairs_hook=_unique_object)
        if meta.keys() - {"method", "path", "device"} - material_http.RELAY_HEADERS:
            raise ValueError
        forwarded = {"Authorization": "Bearer " + self.secret, "X-Device-Id": self.device}
        for name in material_http.RELAY_HEADERS & meta.keys():
            value = meta[name]
            if not isinstance(value, str):
                raise ValueError
            forwarded[name] = value
        headers = Headers(forwarded)
        source = await run_in_threadpool(
            material_http.paired_source, headers, self.material.pairing, self.material.shared_token
        )
        self.upload = await run_in_threadpool(self.material.preflight, headers, source)
        self.headers = forwarded

    def legacy_headers(self, meta: dict) -> dict[str, str]:
        path, method = self.path, self.method
        if self.request.headers.get("x-ear-invite-id"):
            if (path, method) != ("/api/v1/pair", "POST"):
                raise ValueError
            headers = {"X-Ear-Invitation": self.secret}
        else:
            if not (
                (path, method) == ("/api/v1/record", "POST")
                or (
                    method == "GET" and re.fullmatch(r"/api/v1/transcription/[\w-]+\?limit=1", path)
                )
                or (
                    method == "PUT"
                    and re.fullmatch(r"/api/v1/transcription/[\w-]+/chunks/[0-9]+", path)
                )
            ):
                raise ValueError
            headers = {"Authorization": "Bearer " + self.secret}
        headers["X-Device-Id"] = self.device
        for name in ("Content-Type", "X-User-Id", "X-Ear-Final"):
            if name in meta:
                headers[name] = meta[name]
        return headers


async def decrypt(request: Request, out: BinaryIO, key: bytes, budget: _UploadBudget) -> None:
    cipher = AESGCM(key)
    buf = bytearray()
    index = 0
    wire_bytes = 0
    final = False
    # The route is hidden until the metadata decrypts. Only the material lane
    # keeps this deadline for the whole body after route classification.
    deadline = asyncio.timeout(material_http.BODY_SECONDS if budget.material is not None else None)
    try:
        async with deadline, aclosing(request.stream()) as stream:
            async for part in stream:
                # ASGI chunk boundaries are independent of relay frames.
                view = memoryview(part)
                for offset in range(0, len(view), CHUNK):
                    if deadline.when() is not None:
                        await asyncio.sleep(0)
                    buf.extend(view[offset : offset + CHUNK])
                    while len(buf) >= 4:
                        size = int.from_bytes(buf[:4], "big")
                        if size > CHUNK or final:
                            raise ValueError
                        if len(buf) < 20 + size:
                            break
                        frame = cipher.decrypt(
                            index.to_bytes(12, "big"), bytes(buf[4 : size + 20]), None
                        )
                        wire_bytes += 20 + size
                        if payload := await budget.payload(frame, wire_bytes, deadline):
                            out.write(payload)
                        del buf[: size + 20]
                        index += 1
                        final = size == 0
    except TimeoutError:
        if not deadline.expired():
            raise
        raise HTTPException(408, "Relay upload timed out") from None
    if buf or not final or budget.prefix is not None:
        raise ValueError
    if budget.upload is not None:
        budget.upload.check_size(budget.body_bytes, complete=True)
    out.seek(0)


def create_relay(pairing: Pairing, origin: FastAPI) -> FastAPI:
    native_phone = getattr(origin.state, "native_phone", None)
    material = cast(
        "material_http.MaterialHTTP | None", getattr(origin.state, "material_upload", None)
    )

    @asynccontextmanager
    async def lifespan(app):
        async with origin.router.lifespan_context(origin):
            yield

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.get("/health")
    def health(device: str, challenge: str):
        secret = pairing.credential(device)
        if not secret or not re.fullmatch("[0-9a-f]{32}", challenge):
            raise HTTPException(403)
        return {
            "proof": hmac.digest(
                secret.encode(), ("ear-health-v1:" + challenge).encode(), "sha256"
            ).hex()
        }

    @app.post("/api/v1/relay")
    async def relay(request: Request):
        device = request.headers.get("x-device-id", "")
        ticket = request.headers.get("x-ear-request", "")
        invitation = request.headers.get("x-ear-invite-id")
        if not re.fullmatch("[0-9a-f]{32}", ticket):
            raise HTTPException(400)
        if invitation:
            with closing(pairing.connect()) as db:
                secrets = db.execute("SELECT secret FROM invites WHERE expires>=?", (time.time(),))
                secret = next(
                    (s for (s,) in secrets if hashlib.sha256(s.encode()).hexdigest() == invitation),
                    None,
                )
        else:
            secret = pairing.credential(device)
        if not secret:
            raise HTTPException(403)
        budget = _UploadBudget(
            request,
            device,
            secret,
            material,
            native_phone.limit if native_phone is not None else None,
            native_phone is None or device.lower() == native_phone.device,
        )
        # TemporaryFile is owner-only and has no visible plaintext filename on POSIX.
        with tempfile.TemporaryFile() as plain:
            try:
                await decrypt(request, plain, derive(secret, "request", ticket), budget)
            except (InvalidTag, ValueError, KeyError, TypeError, RecursionError, ClientDisconnect):
                raise HTTPException(400, "Invalid envelope") from None

            async def body() -> AsyncIterator[bytes]:
                while data := plain.read(CHUNK):
                    yield data

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=origin), base_url="http://local"
            ) as client:
                result = await client.request(
                    budget.method, budget.path, headers=budget.headers, content=body()
                )
            key = derive(secret, "response", ticket)
            nonce = os.urandom(12)
            status = str(result.status_code).encode()
            encrypted = nonce + AESGCM(key).encrypt(nonce, result.content, status)
            receipt = hmac.digest(derive(secret, "receipt", ticket), status, "sha256").hex()
            return Response(
                encrypted,
                result.status_code,
                headers={"X-Ear-Receipt": receipt, "Cache-Control": "no-store"},
            )

    return app
