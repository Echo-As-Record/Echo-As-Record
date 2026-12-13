"""Official single-account HTTP surface; the host retains authentication and policy."""

from __future__ import annotations

from asyncio import Lock
from collections.abc import Mapping
from pathlib import Path

from ear_api.boundary import RECORDING_UPLOADS, response
from ear_api.builtins import Capability
from ear_api.client_support.paths import RECORDING_RECEIPTS
from ear_api.client_support.upload_status import recording_list, recording_status
from ear_api.config import Binding, Settings
from ear_api.upstream import GatewayError, Upstream
from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from ear_adapter.http_result import recording_result
from ear_adapter.http_upload import accept_recording
from ear_adapter.module_runtime import open_intake, readiness
from ear_adapter.recording_intake import IntakeStorageError, RecordingIntake


class _UploadPage(StaticFiles):
    def __init__(self, item):
        super().__init__(directory=Path(__file__).with_name("recording_page"))
        self.item = item
        self.assets = StaticFiles(directory=item.directory) if item else None
        from ear_api import app as host

        self.shared = StaticFiles(directory=Path(host.__file__).with_name("static"))

    async def get_response(self, path, scope):
        if path == ".":
            path = "recording-upload.html"
        if path == "module-ui.js":
            return await self.shared.get_response(path, scope)
        if (
            path in {"recording.js", "recording-view.css"}
            and self.assets
            and self.item.asset_file(path)
        ):
            return await self.assets.get_response(path, scope)
        if path not in {"recording-upload.html", "recording-upload.js", "recording-upload.css"}:
            raise HTTPException(status_code=404)
        return await super().get_response(path, scope)


def mount(
    app: FastAPI,
    *,
    item,
    settings: Settings,
    remote: Upstream,
    authenticated,
    enabled,
    task_settings=None,
    **_bindings,
) -> Capability:
    root = settings.recording_intake_root
    if root is None:
        return Capability(False)
    _routes(
        app,
        intake=open_intake(root),
        settings=settings,
        remote=remote,
        authenticated=authenticated,
        recording_enabled=enabled,
        task_settings=task_settings,
    )
    if settings.static_dir is not None:
        app.mount("/recording-upload", _UploadPage(item), name="recording-upload")
    return Capability(True, lambda: readiness(root))


def _routes(
    app: FastAPI,
    *,
    intake: RecordingIntake,
    settings: Settings,
    remote: Upstream,
    authenticated,
    recording_enabled,
    task_settings,
) -> None:
    from ear_api.app import pagination, params, valid_id

    owner = settings.recording_owner
    upload_slot = Lock()

    def recording_binding(request: Request) -> Binding:
        binding = authenticated(request)
        if binding != owner:
            raise GatewayError(403, "recording_owner_required")
        return binding

    def require_recording_admission() -> None:
        if not recording_enabled():
            raise GatewayError(503, "recording_upload_disabled")

    @app.post(RECORDING_UPLOADS)
    async def upload_recording(request: Request):
        binding = recording_binding(request)
        require_recording_admission()

        def verify_owner() -> Mapping[str, object] | None:
            with remote.client(binding):
                pass
            # Admission can change while verifying identity or staging the body.
            require_recording_admission()
            if task_settings is None:
                return None
            bound = task_settings()
            if bound is None:
                raise GatewayError(503, "recording_upload_disabled")
            return bound.global_settings.values

        # Admit only one active upload before its body is read or staged.
        if upload_slot.locked():
            raise GatewayError(429, "recording_upload_busy")
        async with upload_slot:
            receipt = await accept_recording(intake, request, settings, verify_owner)
        return response(
            {"id": receipt.id, "duplicate": receipt.duplicate, "state": receipt.state},
            200 if receipt.duplicate else 202,
        )

    @app.get(RECORDING_RECEIPTS)
    @app.get(RECORDING_UPLOADS, include_in_schema=False)
    def list_recordings(request: Request):
        binding = recording_binding(request)
        params(request, set())
        if request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        with remote.client(binding):
            return response(recording_list(intake, enabled=recording_enabled()))

    @app.get(RECORDING_RECEIPTS + "/{job_id}")
    @app.get(RECORDING_UPLOADS + "/{job_id}", include_in_schema=False)
    def get_recording_status(job_id: str, request: Request):
        binding = recording_binding(request)
        if request.scope["query_string"] or request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        valid_id(job_id)
        with remote.client(binding):
            return response(recording_status(intake, job_id))

    def material_job(receipt_id: str, request: Request):
        item = request.scope.get("ear_api.original")
        if not item or item["id"] != receipt_id:
            raise GatewayError(404, "not_found")
        if item["state"] == "accepted":
            return None
        try:
            return intake.material_status(item["source"], receipt_id)
        except IntakeStorageError:
            raise GatewayError(503, "recording_intake_unavailable") from None

    @app.get("/v1/materials/{receipt_id}/processing")
    def processing(receipt_id: str, request: Request):
        binding = recording_binding(request)
        if request.scope["query_string"] or request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        with remote.client(binding):
            job = material_job(receipt_id, request)
            return response(
                {"id": receipt_id, "state": request.scope["ear_api.original"]["state"], "job": job}
            )

    @app.get("/v1/materials/{receipt_id}/records")
    def records(receipt_id: str, request: Request):
        recording_binding(request)
        job = material_job(receipt_id, request)
        if job is None:
            raise GatewayError(404, "not_found")
        return get_recording_result(str(job["id"]), request)

    @app.get(RECORDING_UPLOADS + "/{job_id}/result")
    def get_recording_result(job_id: str, request: Request):
        binding = recording_binding(request)
        valid_id(job_id)
        values = params(request, {"part", "limit", "cursor"})
        part = values.get("part", "all")
        limit, cursor = pagination({"limit": "32", **values})
        if part not in {"all", "transcript", "ambient"} or (part == "all" and cursor):
            raise GatewayError(422, "invalid_input")
        if request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        with remote.client(binding) as client:
            try:
                audio_id = intake.published_audio_ref_id(job_id)
                gaps = intake.published_gaps(job_id) if audio_id and part == "all" else []
            except IntakeStorageError:
                raise GatewayError(503, "recording_intake_unavailable") from None
            if audio_id is None:
                raise GatewayError(404, "not_found")
            with client.snapshot() as reader:
                result = recording_result(
                    reader,
                    audio_id,
                    limit=limit,
                    part=part,
                    transcript_cursor=cursor if part == "transcript" else None,
                    ambient_cursor=cursor if part == "ambient" else None,
                )
                if gaps:
                    result["recognition_gaps"] = gaps
                return response(result)
