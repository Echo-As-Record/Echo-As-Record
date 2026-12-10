"""HTTP boundary; credentials are checked before parsing multipart bodies."""

import asyncio
import hmac
import os
from pathlib import Path
from typing import BinaryIO, cast

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ear_ingest import material_http, native
from ear_ingest.limited import native_form
from ear_ingest.pairing import Pairing
from ear_ingest.record import component, parse
from ear_ingest.store import persist


def create_app(pairing: Pairing | None = None) -> FastAPI:
    token = os.environ.get("EAR_INGEST_TOKEN", "")
    if not token.strip():
        raise RuntimeError("EAR_INGEST_TOKEN must be configured")
    root = Path(os.environ.get("EAR_INGEST_INBOX_ROOT", "~/.local/share/ear/inbox/brain"))
    material_upload = material_http.configure(pairing, token)
    native_phone = native.phone_config()
    intake = None
    if native_phone is not None:
        from ear_adapter.recording_intake import RecordingIntake

        intake = RecordingIntake(native_phone.root)

    app = FastAPI()
    app.state.native_phone = native_phone
    app.state.material_upload = material_upload
    if material_upload is not None:
        app.add_api_route(material_http.PATH, material_upload.receive, methods=["POST"])
    if upstream := os.environ.get("EAR_TRANSCRIPTION_URL"):
        from ear_ingest.transcription import transcription_router

        app.include_router(transcription_router(token, upstream, pairing=pairing))

    if pairing:

        @app.post("/api/v1/pair")
        def pair(request: Request):
            try:
                device = component(request.headers.get("x-device-id", "")).lower()
            except ValueError:
                raise HTTPException(400, "Invalid device") from None
            token = pairing.claim(request.headers.get("x-ear-invitation", ""), device)
            if token is None:
                raise HTTPException(403, "Invalid or expired invitation")
            return {"receiver": pairing.id, "token": token}

    @app.get("/health")
    def health(challenge: str = "", device: str = "") -> dict:
        if not challenge:
            return {"ok": True}
        if len(challenge) != 32 or any(c not in "0123456789abcdef" for c in challenge):
            raise HTTPException(400, "Invalid challenge")
        secret = pairing.credential(device) if device and pairing else token
        if not secret or (device and not pairing):
            raise HTTPException(403, "Unknown device")
        proof = hmac.digest(secret.encode(), ("ear-health-v1:" + challenge).encode(), "sha256")
        return {"ok": True, "proof": proof.hex()}

    @app.post("/api/v1/record")
    @app.post("/api/v1/instances/{instance}/service/api/v1/record")
    async def record(request: Request) -> dict:
        auth = request.headers.get("authorization", "")
        scheme, _, supplied = auth.partition(" ")
        matched = hmac.compare_digest(supplied.encode(), token.encode())
        if not matched and pairing:
            paired = pairing.credential(request.headers.get("x-device-id", "").lower())
            matched = bool(paired) and hmac.compare_digest(
                supplied.encode(), (paired or "").encode()
            )
        if scheme.lower() != "bearer" or not matched:
            raise HTTPException(401, "Invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
        try:
            if native_phone is not None and len(request.headers.getlist("x-device-id")) != 1:
                raise ValueError("Expected one X-Device-Id")
            device = component(request.headers.get("x-device-id", "")).lower()
            if native_phone is not None and device != native_phone.device:
                raise HTTPException(403, "Device is not enabled for native recording uploads")
            legacy = request.path_params.get("instance")
            if legacy is not None and legacy.lower() != f"brain___{device}":
                raise ValueError("Legacy instance must match X-Device-Id")
            if (
                not request.headers.get("content-type", "")
                .lower()
                .startswith("multipart/form-data")
            ):
                raise ValueError("Expected multipart/form-data")
            form_context = (
                native_form(request, native_phone.limit)
                if native_phone is not None
                else request.form(max_files=1, max_fields=12)
            )
            async with form_context as form:
                payload, upload = parse(form, native=intake is not None)
                if intake is not None and native_phone is not None:
                    if not upload.size:
                        raise ValueError("Empty recording upload")
                    start, end = native.phone_times(payload)
                    if start < native_phone.after:
                        raise ValueError("Recording segment starts before native upload activation")
                    pending = run_in_threadpool(
                        native.accept,
                        intake,
                        cast(BinaryIO, upload.file),
                        root=native_phone.root,
                        device=device,
                        group=payload["group_id"],
                        index=payload["segment_meta"]["segmentIndex"],
                        record_type=payload["type"],
                        start=start,
                        end=end,
                        media=upload.content_type or "",
                    )
                else:
                    if user := request.headers.get("x-user-id"):
                        payload["user_id"] = user
                    pending = run_in_threadpool(persist, root, device, payload, upload)
                # A cancelled request must not close UploadFile while its worker is copying.
                work = asyncio.create_task(pending)
                try:
                    result = await asyncio.shield(work)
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
        except native.NativeConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except (ValueError, OverflowError) as exc:
            raise HTTPException(400, str(exc)) from None
        return result

    return app
