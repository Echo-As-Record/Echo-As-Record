"""Opt-in phone transport; the materials inbox owns durable intake and deduplication."""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import tempfile
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

from ear_ingest.pairing import Pairing
from ear_ingest.record import component

if TYPE_CHECKING:
    from ear_contracts.source_material import Material
    from ear_materials import Inbox, Policy

PATH = "/api/v1/source-materials"
BODY_SECONDS = 300
STAGE_CHUNK = 64 << 10
MAX_BODY_BYTES = 512 << 20
MATERIAL_HEADERS = {
    "Content-Type": "media_type",
    "X-Ear-Material-Kind": "kind",
    "X-Ear-Material-Version": "version",
    "X-Ear-Material-Id": "material_id",
    "X-Ear-Material-Captured-At": "captured_at",
    "X-Ear-Material-Ended-At": "ended_at",
    "X-Ear-Material-Capture-Id": "capture_id",
}
RELAY_HEADERS = {*MATERIAL_HEADERS, "Content-Length"}
OPTIONAL_FIELDS = {"ended_at", "capture_id"}


def _unauthorized() -> HTTPException:
    return HTTPException(401, "Invalid device credential", headers={"WWW-Authenticate": "Bearer"})


def paired_source(headers: Headers, pairing: Pairing, shared_token: str) -> str:
    auth = headers.getlist("authorization")
    if len(auth) != 1:
        raise _unauthorized()
    scheme, _, supplied = auth[0].partition(" ")
    if (
        scheme.lower() != "bearer"
        or not re.fullmatch(r"[!-~]{1,1024}", supplied)
        or "," in supplied
    ):
        raise _unauthorized()
    if hmac.compare_digest(supplied.encode(), shared_token.encode()):
        raise _unauthorized()
    devices = headers.getlist("x-device-id")
    try:
        if len(devices) != 1:
            raise ValueError
        device = component(devices[0]).lower()
    except ValueError:
        raise HTTPException(400, "Invalid device header") from None
    secret = pairing.credential(device)
    if not secret or not hmac.compare_digest(supplied.encode(), secret.encode()):
        raise _unauthorized()
    return f"phone:{device}"


def _value(headers: Headers, name: str, *, optional: bool = False) -> str | None:
    values = headers.getlist(name)
    if not values and optional:
        return None
    # A comma also rejects values that a proxy has combined into one header.
    if len(values) != 1 or not re.fullmatch(r"[!-~]{1,1024}", values[0]) or "," in values[0]:
        raise HTTPException(400, f"Invalid {name}")
    return values[0]


@dataclass(frozen=True, slots=True)
class Upload:
    material: Material
    limit: int
    declared: int | None

    def check_size(self, size: int, *, complete: bool = False) -> None:
        if size > self.limit:
            raise HTTPException(413, "Material body too large")
        if self.declared is not None and (
            size > self.declared or (complete and size != self.declared)
        ):
            raise HTTPException(400, "Content-Length mismatch")
        if complete and not size:
            raise HTTPException(400, "Empty material body")


@dataclass(frozen=True, slots=True)
class MaterialHTTP:
    root: Path
    inbox: Inbox
    policy: Policy
    pairing: Pairing
    shared_token: str

    def preflight(self, headers: Headers, source: str) -> Upload:
        from ear_contracts.source_material import Material
        from ear_materials import MaterialConflict, MaterialRejected, MaterialUnavailable

        if "content-encoding" in headers or any(
            name.startswith("x-ear-material-") and name not in _MATERIAL_HEADER_NAMES
            for name in headers
        ):
            raise HTTPException(400, "Unsupported material header")
        metadata: dict[str, str | int | None] = {
            field: _value(headers, name, optional=field in OPTIONAL_FIELDS)
            for name, field in MATERIAL_HEADERS.items()
        }
        version = metadata["version"]
        if not isinstance(version, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", version):
            raise HTTPException(400, "Invalid material version")
        metadata["version"] = int(version)
        try:
            material = Material.model_validate(metadata, strict=True)
        except ValidationError:
            raise HTTPException(400, "Invalid material metadata") from None
        try:
            limit = min(MAX_BODY_BYTES, self.inbox.limit(source, material, self.policy))
        except MaterialConflict:
            raise HTTPException(409, "Material conflicts with an accepted upload") from None
        except MaterialRejected:
            raise HTTPException(403, "Material upload not allowed") from None
        except (MaterialUnavailable, OSError):
            raise HTTPException(503, "Material intake unavailable") from None
        length = _value(headers, "Content-Length", optional=True)
        if length is not None and not re.fullmatch(r"[0-9]{1,19}", length):
            raise HTTPException(400, "Invalid Content-Length")
        encoding = headers.getlist("transfer-encoding")
        if encoding and (
            length is not None or [value.lower() for value in encoding] != ["chunked"]
        ):
            raise HTTPException(400, "Invalid request framing")
        upload = Upload(material, limit, int(length) if length is not None else None)
        if upload.declared is not None:
            upload.check_size(upload.declared, complete=True)
        return upload

    async def receive(self, request: Request) -> JSONResponse:
        from ear_materials import MaterialConflict, MaterialRejected, MaterialUnavailable

        if request.scope.get("raw_path", PATH.encode()) != PATH.encode() or request.scope.get(
            "query_string"
        ):
            raise HTTPException(404)
        try:
            source = await run_in_threadpool(
                paired_source, request.headers, self.pairing, self.shared_token
            )
            upload = await run_in_threadpool(self.preflight, request.headers, source)
            with tempfile.TemporaryFile(dir=self.root) as stage:
                seen = 0
                deadline = asyncio.timeout(BODY_SECONDS)
                try:
                    async with deadline, aclosing(request.stream()) as stream:
                        async for chunk in stream:
                            seen += len(chunk)
                            upload.check_size(seen)
                            view = memoryview(chunk)
                            for offset in range(0, len(view), STAGE_CHUNK):
                                stage.write(view[offset : offset + STAGE_CHUNK])
                                await asyncio.sleep(0)  # Honor the deadline with buffered input.
                except TimeoutError:
                    if not deadline.expired():
                        raise
                    raise HTTPException(408, "Material body timed out") from None
                upload.check_size(seen, complete=True)
                stage.seek(0)
                receipt = await _accept(self.inbox, source, upload.material, stage, self.policy)
        except MaterialConflict:
            raise HTTPException(409, "Material conflicts with an accepted upload") from None
        except MaterialRejected:
            raise HTTPException(400, "Material rejected") from None
        except (MaterialUnavailable, OSError):
            raise HTTPException(503, "Material intake unavailable") from None
        except ClientDisconnect:
            raise HTTPException(400, "Incomplete material body") from None
        return JSONResponse(
            {"id": receipt.id, "state": receipt.state, "duplicate": receipt.duplicate},
            headers={"Cache-Control": "no-store"},
        )


_MATERIAL_HEADER_NAMES = {key.lower() for key in MATERIAL_HEADERS}


async def _accept(inbox: Inbox, source: str, material: Material, stream: BinaryIO, policy: Policy):
    # Keep the private file open until the worker stops even if the HTTP task is cancelled.
    work = asyncio.create_task(run_in_threadpool(inbox.accept, source, material, stream, policy))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not work.cancelled():
            work.exception()
        raise


def configure(pairing: Pairing | None, shared_token: str) -> MaterialHTTP | None:
    root_value = os.environ.get("EAR_MATERIAL_ROOT", "")
    policy_value = os.environ.get("EAR_MATERIAL_POLICY", "")
    if not root_value and not policy_value:
        return None
    if not root_value or not policy_value or pairing is None:
        raise RuntimeError(
            "Material uploads require EAR_MATERIAL_ROOT, EAR_MATERIAL_POLICY and pairing"
        )
    root, policy = Path(root_value).expanduser(), Path(policy_value).expanduser()
    if not root.is_absolute() or not policy.is_absolute():
        raise RuntimeError("EAR_MATERIAL_ROOT and EAR_MATERIAL_POLICY must be absolute paths")

    from ear_materials import Inbox, Policy

    return MaterialHTTP(root, Inbox(root), Policy.from_file(policy), pairing, shared_token)
