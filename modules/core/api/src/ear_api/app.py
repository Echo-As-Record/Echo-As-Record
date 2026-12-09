"""Standalone gateway; storage owns authoritative changes, not local audio staging."""

from __future__ import annotations

import re
from asyncio import Lock
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from ear_adapter.recording_intake import IntakeStorageError, RecordingIntake
from ear_contracts import RawRecord, SemanticRecord, SystemRecord, is_id
from ear_contracts.base import UtcDatetime
from ear_contracts.location_upload import LocationUpload
from ear_contracts.optional_sources import CHAT_TYPES
from ear_contracts.sequential import SequentialRecord
from ear_contracts.source_evidence import SOURCE_EVIDENCE
from ear_extraction.attribution_reads import DOMAINS, relation_for
from ear_extraction.domain import Interval
from ear_sequential_records import source_timeline
from ear_storage.management_input import ManagementInput
from ear_storage.week_coverage import SLOT_SECONDS, parse_days
from ear_storage_client import Query, TimeRange
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from starlette.datastructures import QueryParams
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, RedirectResponse, Response
from starlette.routing import Route, Router
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from ear_api import evidence, transcript_search
from ear_api.account_model_settings import (
    ACCOUNT_MODEL,
    ACCOUNT_MODEL_MAX_TEXT,
    AccountModelSettings,
    parse_account_model_change,
)
from ear_api.account_module_controls import (
    MODULE_CONTROLS,
    AccountModuleControls,
    ModulePreference,
    PolicySnapshot,
)
from ear_api.boundary import (
    RECORDING_UPLOADS,
    USER_MODULE_REVISION_MAX,
    USER_MODULES,
    Boundary,
    failure,
    response,
)
from ear_api.business import (
    BUSINESS_TYPES,
    feedback_status,
    management_result,
    preview_reextract,
    submit_feedback,
)
from ear_api.config import Binding, Settings
from ear_api.effective_time import TimeProjection
from ear_api.execution import (
    PROTOCOL_BLOCKER,
    ActionAdapter,
    ExecutionPump,
    ExecutionService,
    journal_status,
)
from ear_api.execution_http import (
    RECOVERY_INPUT,
    PrepareInput,
    PumpInput,
    projection,
    pump_once,
    recover,
)
from ear_api.execution_journal import ExecutionJournal, JournalUnavailable
from ear_api.location_upload import CONFIRM, LOCATION_UPLOADS, LocationConnection
from ear_api.model_settings import (
    ModelSelection,
    ModelSettings,
    ModelSettingsConflict,
    ModelSettingsUnavailable,
)
from ear_api.models import MAX_REVISION, FeedbackInput, load_json_object
from ear_api.module_center import ModuleCenter, ModuleControl, ModuleId
from ear_api.module_manifests import (
    InstalledCatalog,
    InstalledModule,
    discover_installed_modules,
    discover_internal_modules,
)
from ear_api.module_settings import ModuleSettingsChange, ModuleSettingsStore
from ear_api.recording_result import recording_result
from ear_api.recording_upload import accept_recording, recording_list, recording_status
from ear_api.upstream import GatewayError, Upstream
from ear_api.user_modules import UserModules


class _FlatPageFiles(StaticFiles):
    """Serve only the named flat page's HTML, JS and CSS assets."""

    def __init__(
        self, directory: Path, *, page: str, recording_module: InstalledModule | None = None
    ) -> None:
        super().__init__(directory=directory)
        self.page = page
        self.recording_module = recording_module
        self.recording_assets = (
            StaticFiles(directory=recording_module.directory) if recording_module else None
        )
        self.extra_assets: dict[str, StaticFiles] = {}
        if page == "recording-upload":
            self.extra_assets["module-ui.js"] = StaticFiles(
                directory=Path(__file__).with_name("static")
            )

    async def get_response(self, path: str, scope: Scope) -> Response:
        if path == ".":
            path = f"{self.page}.html"
        allowed = {f"{self.page}.html", f"{self.page}.js", f"{self.page}.css"}
        if self.page == "results":
            if path == "results.html" and "timeline" in QueryParams(scope["query_string"]).getlist(
                "view"
            ):
                raise HTTPException(status_code=404)
            allowed.update(
                {
                    "katex.min.js",
                    "KaTeX-LICENSE.txt",
                    "results-settings.js",
                    "results-user-modules.js",
                    "module-center.js",
                    "module-ui.js",
                    "results-modules.js",
                    "web-reader.js",
                }
            )
        if self.page == "recording-upload" and path in {"recording.js", "recording-view.css"}:
            if (
                self.recording_assets is None
                or self.recording_module is None
                or self.recording_module.asset_file(path) is None
            ):
                raise HTTPException(status_code=404)
            return await self.recording_assets.get_response(path, scope)
        if self.page == "settings":
            if path == "settings.html":
                path = "model-settings.html"
            allowed = {
                "model-settings.html",
                "model-settings.js",
                "model-settings.css",
                "settings.js",
            }
        if self.page == "model-settings":
            allowed.add("settings.js")
        if self.page == "plugin-admin":
            path = "index.html" if path == "plugin-admin.html" else path
            allowed = {"index.html", "app.js", "core.js", "styles.css"}
        if path not in allowed and path not in self.extra_assets:
            raise HTTPException(status_code=404)
        source = self.extra_assets.get(path)
        if source is not None:
            return await source.get_response(path, scope)
        return await super().get_response(path, scope)


def valid_id(value: str) -> str:
    if not is_id(value):
        raise GatewayError(422, "invalid_input")
    return value


def body(
    request: Request,
    *,
    empty: bool = False,
    authority: bool = True,
    expected_revision_max: int = MAX_REVISION,
    max_text_length: int = 8192,
) -> dict[str, Any]:
    raw = request.scope["ear_api.body"]
    if empty and raw in (b"", b"{}"):
        return {}
    if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
        raise GatewayError(415, "json_required")

    data = load_json_object(
        raw,
        authority=authority,
        expected_revision_max=expected_revision_max,
        max_text_length=max_text_length,
    )
    if empty and data:
        raise ValueError("empty body required")
    return data


def params(request: Request, allowed: set[str]) -> dict[str, str]:
    items = list(request.query_params.multi_items())
    result = dict(items)
    if len(result) != len(items) or not set(result) <= allowed:
        raise GatewayError(422, "invalid_input")
    return result


def integer(value: str, minimum: int = 1, maximum: int = 100) -> int:
    if not re.fullmatch(r"[0-9]{1,10}", value) or not minimum <= int(value) <= maximum:
        raise GatewayError(422, "invalid_input")
    return int(value)


def pagination(values: dict[str, str], *, max_cursor: int = 512) -> tuple[int, str | None]:
    cursor = values.get("cursor")
    if cursor is not None and (not cursor or len(cursor) > max_cursor):
        raise GatewayError(422, "invalid_input")
    return integer(values.get("limit", "50")), cursor


class RecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    operation: Literal["verify", "confirm_executed", "retry"]
    expected_revision: int = Field(strict=True, ge=1, le=2147483647)
    acknowledge_duplicate_risk: bool = Field(default=False, strict=True)


def create_app(
    settings: Settings,
    *,
    upstream: Upstream | None = None,
    execution: ExecutionService | None = None,
    adapter: ActionAdapter | None = None,
    time_projection: TimeProjection | None = None,
    user_modules: UserModules | None = None,
    installed_catalog: InstalledCatalog | None = None,
    production_multiuser: bool = False,
    account_controls: AccountModuleControls | None = None,
    account_model: AccountModelSettings | None = None,
    asset_catalog: InstalledCatalog | None = None,
    managed_materials_root: Path | None = None,
    managed_subject: str | None = None,
) -> FastAPI:
    if (account_controls is not None or account_model is not None) and not production_multiuser:
        raise ValueError("account settings require production multiuser mode")
    remote = upstream or Upstream(settings)
    selection = (
        ModelSettings(settings.model_settings_file)
        if settings.model_settings_file is not None
        and (not settings.test_no_auth or settings.test_no_auth_model_settings)
        else None
    )
    intake = (
        RecordingIntake(settings.recording_intake_root)
        if settings.recording_intake_root is not None
        else None
    )
    if settings.execution_action_v2 and execution is not None:
        raise ValueError("action_v2_requires_explicit_adapter_and_journal")
    if isinstance(execution, ExecutionPump):
        raise ValueError("action_v2_requires_explicit_adapter_and_journal")
    if execution is not None and (settings.execution_journal is not None or adapter is not None):
        raise ValueError("ambiguous_execution_configuration")
    if adapter is not None and settings.execution_journal is None:
        raise ValueError("execution_journal_required")
    journal = execution.journal if execution is not None else None
    trusted_adapter = execution.adapter if execution is not None else adapter

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        nonlocal journal
        if settings.execution_journal is None:
            # Injected execution services are borrowed; their owner closes the journal.
            yield
        else:
            with ExecutionJournal(settings.execution_journal) as owned:
                journal = owned
                try:
                    yield
                finally:
                    journal = None

    app = FastAPI(
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
        lifespan=lifespan,
    )
    v2_enabled = settings.execution_action_v2 and adapter is not None
    app.state.execution_http_enabled = v2_enabled
    app.state.internal_module_catalog = discover_internal_modules()

    def current_journal() -> ExecutionJournal | None:
        if settings.execution_journal is not None and journal is None:
            raise JournalUnavailable()
        return journal

    app.add_middleware(
        Boundary,
        settings=settings,
        user_modules_enabled=user_modules is not None,
        account_model_enabled=account_model is not None,
        managed_materials_enabled=managed_materials_root is not None,
    )
    static_dir = settings.static_dir
    # The Web asset routes and Module Center use the same validated startup snapshot.
    catalog = installed_catalog
    if catalog is None:
        catalog = (
            discover_installed_modules(external_dir=settings.external_modules_directory)
            if static_dir is not None
            or settings.module_center_directory is not None
            or settings.external_modules_directory is not None
            else {}
        )
    if not production_multiuser:
        # Only a managed personal lane can be bound to the device inbox reader.
        catalog = {key: item for key, item in catalog.items() if key != "raw_materials"}
    assets = catalog if asset_catalog is None else asset_catalog
    center = (
        ModuleCenter(
            settings.module_center_directory,
            catalog=catalog,
            runtime=settings.external_modules_runtime_directory,
        )
        if settings.module_center_directory is not None
        or settings.external_modules_directory is not None
        else None
    )
    external_ids = {module_id for module_id, item in catalog.items() if item.external}

    location = (
        LocationConnection(settings, remote)
        if settings.location_upload_storage_token is not None
        else None
    )

    def policy_enabled(module: str, policy: PolicySnapshot | None = None) -> bool:
        if account_controls is None:
            return True
        return module in catalog and (policy or account_controls.snapshot()).enabled(module)

    def require_application(module: str) -> PolicySnapshot | None:
        # Only app-specific projections use this gate. Shared reads still depend
        # on Storage grants, not on which application a user has enabled.
        if account_controls is None:
            return None
        policy = account_controls.snapshot()
        if not policy_enabled(module, policy):
            raise GatewayError(404, "not_found")
        return policy

    def location_enabled(policy: PolicySnapshot | None = None) -> bool:
        return (
            location is not None
            and policy_enabled("location_upload", policy)
            and (center is None or center.policy_enabled("location_upload"))
        )

    def recording_enabled(policy: PolicySnapshot | None = None) -> bool:
        return (
            intake is not None
            and policy_enabled("recording_upload", policy)
            and (center is None or center.policy_enabled("recording_upload"))
        )

    def chat_enabled(policy: PolicySnapshot | None = None) -> bool:
        return settings.chat_evidence_read and policy_enabled("librechat", policy)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _exc):
        return failure(422, "invalid_input")

    @app.exception_handler(HTTPException)
    async def http_error(_request, exc):
        return failure(
            exc.status_code, "not_found" if exc.status_code == 404 else "request_rejected"
        )

    def authenticated(request: Request, *, admin: bool = False, session: bool = False) -> Binding:
        # Endpoint-owned flags, never request-supplied role selectors. The selected
        # binding flows unchanged into storage and feedback identity/source audit.
        binding = settings.authenticate(
            request.headers.getlist("authorization"), admin=admin, session=session
        )
        if binding is None:
            raise GatewayError(401, "unauthenticated")
        if admin and binding.role != "admin":
            raise GatewayError(403, "admin_required")
        if production_multiuser and not (admin or session) and binding.role != "user":
            raise GatewayError(403, "user_required")
        return binding

    def business_type(value: str) -> str:
        if value not in BUSINESS_TYPES:
            raise GatewayError(404, "not_found")
        return value

    def check_relation_type(reader, data_type: str) -> None:
        for entity, (_, relation) in DOMAINS.items():
            if data_type == relation:
                relation_for(reader.registry, entity)  # verifies trusted core writer and type

    @app.get("/health/live")
    def live(request: Request):
        params(request, set())
        return response({"status": "alive"})

    @app.get("/health/ready")
    def ready(request: Request):
        params(request, set())
        if production_multiuser:
            with remote.client(authenticated(request)):
                pass
        healthy = remote.ready()
        return response(
            {"status": "ready" if healthy else "unavailable", "scope": "api_storage_connectivity"},
            200 if healthy else 503,
        )

    @app.get("/v1/session")
    def session(request: Request):
        params(request, set())
        # Legacy capability discovery is public; production's account view is not.
        capabilities = {"test_no_auth": settings.test_no_auth}
        if production_multiuser:
            binding = authenticated(request, session=account_controls is not None)
            with remote.client(binding):
                pass
            capabilities["multiuser"] = True
            if account_controls is not None:
                capabilities["account_module_controls"] = True
            if binding.role == "admin":
                return response(capabilities)
            if account_model is not None:
                capabilities["account_model_settings"] = True
        policy = account_controls.snapshot() if account_controls is not None else None
        if settings.test_no_auth_model_settings:
            capabilities["test_no_auth_model_settings"] = True
        if chat_enabled(policy):
            capabilities["chat_evidence_read"] = True
        if settings.source_evidence_read:
            capabilities["source_evidence_read"] = True
        if recording_enabled(policy):
            capabilities["recording_upload"] = True
        if location_enabled(policy):
            capabilities["location_upload"] = True
        if center is not None and account_controls is None:
            capabilities["module_center"] = True
        if user_modules is not None:
            capabilities["user_modules"] = True
        return response(capabilities)

    if intake is not None:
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

            def verify_owner() -> None:
                with remote.client(binding):
                    pass
                # Admission can change while verifying identity or staging the body.
                require_recording_admission()

            # Admit only one active upload before its body is read or staged.
            if upload_slot.locked():
                raise GatewayError(429, "recording_upload_busy")
            async with upload_slot:
                receipt = await accept_recording(intake, request, settings, verify_owner)
            return response(
                {"id": receipt.id, "duplicate": receipt.duplicate, "state": receipt.state},
                200 if receipt.duplicate else 202,
            )

        @app.get(RECORDING_UPLOADS)
        def list_recordings(request: Request):
            binding = recording_binding(request)
            params(request, set())
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            with remote.client(binding):
                return response(recording_list(intake, enabled=recording_enabled()))

        @app.get(RECORDING_UPLOADS + "/{job_id}")
        def get_recording_status(job_id: str, request: Request):
            binding = recording_binding(request)
            if request.scope["query_string"] or request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            valid_id(job_id)
            with remote.client(binding):
                return response(recording_status(intake, job_id))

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
                except IntakeStorageError:
                    raise GatewayError(503, "recording_intake_unavailable") from None
                if audio_id is None:
                    raise GatewayError(404, "not_found")
                with client.snapshot() as reader:
                    return response(
                        recording_result(
                            reader,
                            audio_id,
                            limit=limit,
                            part=part,
                            transcript_cursor=cursor if part == "transcript" else None,
                            ambient_cursor=cursor if part == "ambient" else None,
                        )
                    )

    def location_binding(request: Request) -> Binding:
        binding = authenticated(request)
        params(request, set())
        if location is not None and binding != settings.location_owner:
            raise GatewayError(403, "location_owner_required")
        return binding

    @app.post(LOCATION_UPLOADS + "/preview")
    def preview_location(request: Request):
        binding = location_binding(request)
        if not location_enabled():
            raise GatewayError(503, "location_upload_disabled")
        upload = LocationUpload.model_validate(body(request))
        with remote.client(binding):
            return response(upload.preview())

    @app.post(LOCATION_UPLOADS)
    def submit_location(request: Request):
        binding = location_binding(request)
        if location is None or not location_enabled():
            raise GatewayError(503, "location_upload_disabled")
        if request.headers.getlist(CONFIRM) != ["true"]:
            raise GatewayError(422, "location_confirmation_required")
        upload = LocationUpload.model_validate(body(request))
        with remote.client(binding):
            # Recheck admission after identity I/O, immediately before sending.
            if not location_enabled():
                raise GatewayError(503, "location_upload_disabled")
            receipt, status = location.submit(upload)
        return response(receipt, status)

    @app.get(LOCATION_UPLOADS)
    def list_locations(request: Request):
        binding = location_binding(request)
        if request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        if location is None:
            return response({"items": [], "enabled": False})
        with remote.client(binding):
            enabled = location_enabled()
            return response({**location.list(), "enabled": enabled})

    @app.get(LOCATION_UPLOADS + "/{upload_id}")
    def location_detail(upload_id: str, request: Request):
        binding = location_binding(request)
        if request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        valid_id(upload_id)
        if location is None:
            raise GatewayError(404, "not_found")
        with remote.client(binding):
            return response(location.detail(upload_id))

    @app.get("/v1/source-evidence/{record_id}")
    def source_evidence(record_id: str, request: Request):
        if not (settings.chat_evidence_read or settings.source_evidence_read):
            raise GatewayError(404, "not_found")
        # Like other business reads, use the fixed ordinary binding in loopback test mode.
        binding = authenticated(request)
        valid_id(record_id)
        params(request, set())
        chat = chat_enabled()
        if not (chat or settings.source_evidence_read):
            raise GatewayError(404, "not_found")
        with remote.client(binding) as client:
            record = client.get(record_id)
        if not (
            (isinstance(record, SequentialRecord) and chat and record.data_type in CHAT_TYPES)
            or (
                isinstance(record, RawRecord)
                and settings.source_evidence_read
                and record.data_type == SOURCE_EVIDENCE
                and (account_controls is None or record.source.channel != "librechat" or chat)
            )
        ):
            raise GatewayError(404, "not_found")
        text = record.payload.get("title" if record.data_type == "chat_session" else "text")
        if not isinstance(text, str):
            raise GatewayError(404, "not_found")
        return response(
            {
                "id": record.id,
                "kind": record.data_type,
                "start": record.event_start.isoformat().replace("+00:00", "Z"),
                "end": record.event_end.isoformat().replace("+00:00", "Z"),
                "text": text[:20000],
                **(
                    {"channel": record.source.channel, "revision": record.payload["revision"]}
                    if isinstance(record, RawRecord) and record.data_type == SOURCE_EVIDENCE
                    else {}
                ),
            }
        )

    @app.get("/v1/me")
    def me(request: Request):
        params(request, set())
        binding = authenticated(request, session=True)
        with remote.client(binding):
            pass
        return response({"subject": binding.subject, "role": binding.role})

    if user_modules is not None:
        modules = user_modules

        def interaction_subject(request: Request, *, read: bool = True) -> str:
            binding = authenticated(request)
            with remote.client(binding):
                pass  # Verify the current Storage credential even for purely local reads/writes.
            params(request, set())
            if read and request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            return binding.subject

        @app.get(USER_MODULES)
        def user_module_list(request: Request):
            return response(modules.list(interaction_subject(request)))

        @app.get(USER_MODULES + "/{module_id}")
        def user_module_detail(module_id: str, request: Request):
            return response(modules.detail(interaction_subject(request), module_id))

        @app.put(USER_MODULES + "/{module_id}/settings")
        def user_module_settings(module_id: str, request: Request):
            subject = interaction_subject(request, read=False)
            change = body(request, expected_revision_max=USER_MODULE_REVISION_MAX)
            return response(modules.update(subject, module_id, change))

        @app.post(USER_MODULES + "/{module_id}/jobs")
        def user_module_submit(module_id: str, request: Request):
            subject = interaction_subject(request, read=False)
            return response(modules.submit(subject, module_id, body(request)))

        @app.get(USER_MODULES + "/{module_id}/jobs")
        def user_module_jobs(module_id: str, request: Request):
            return response(modules.jobs(interaction_subject(request), module_id))

        @app.get(USER_MODULES + "/{module_id}/jobs/{request_id}")
        def user_module_job(module_id: str, request_id: str, request: Request):
            return response(modules.job(interaction_subject(request), module_id, request_id))

    @app.get("/v1/evidence")
    def transcript_evidence(request: Request):
        binding = authenticated(request)
        values = params(request, {"start", "end", "phrase", "cursor", "limit"})
        adapter = TypeAdapter(UtcDatetime)
        time = TimeRange(
            adapter.validate_python(values.get("start")), adapter.validate_python(values.get("end"))
        )
        phrase = values.get("phrase", "")
        limit, cursor = pagination({"limit": "5", **values})
        if limit > 10 or len(phrase) > 256:
            raise ValueError("invalid search")
        with remote.client(binding) as client, client.snapshot() as reader:
            return response(transcript_search.search(reader, time, phrase, cursor, limit))

    @app.get("/v1/persons")
    def persons(request: Request):
        binding = authenticated(request)
        values = params(request, {"name", "cursor"})
        name = values.get("name", "")
        if not name.strip() or len(name) > 256:
            raise ValueError("invalid name")
        _, cursor = pagination(values)
        with remote.client(binding) as client:
            page = client.query(Query("person", where={"name": name}, limit=10, cursor=cursor))
        return response(
            {
                "items": [{"id": p.id, "name": p.payload.get("name")} for p in page.items],
                "next_cursor": page.next_cursor,
            }
        )

    def read_record_list(data_type: str, request: Request, binding: Binding):
        business_type(data_type)
        values = params(request, {"limit", "cursor", "start", "end", "include_superseded"})
        limit, cursor = pagination(values)
        include = values.get("include_superseded", "false")
        if include not in {"true", "false"}:
            raise ValueError("boolean required")
        time = None
        if "start" in values or "end" in values:
            adapter = TypeAdapter(UtcDatetime)
            time = TimeRange(
                adapter.validate_python(values.get("start")),
                adapter.validate_python(values.get("end")),
            )
        with remote.client(binding) as client:
            check_relation_type(client, data_type)
            query = Query(
                data_type,
                time=time,
                limit=limit,
                cursor=cursor,
                include_superseded=include == "true",
            )
            page = client.query(query)
        return response(
            {
                "items": [r.model_dump(mode="json") for r in page.items],
                "next_cursor": page.next_cursor,
                "consistency": "live",
            }
        )

    def list_records(data_type: str, request: Request):
        return read_record_list(data_type, request, authenticated(request))

    app.add_api_route("/v1/records/{data_type}", list_records, methods=["GET"])

    @app.get("/v1/recording-intervals")
    def recording_intervals(request: Request):
        # Use the current caller's existing audio_ref read grant; do not send file references.
        binding = authenticated(request)
        values = params(request, {"start", "end", "limit", "cursor"})
        limit, cursor = pagination(values)
        adapter = TypeAdapter(UtcDatetime)
        time = TimeRange(
            adapter.validate_python(values.get("start")),
            adapter.validate_python(values.get("end")),
        )
        if not timedelta(0) < time.end - time.start <= timedelta(hours=48):
            raise GatewayError(422, "invalid_input")
        with remote.client(binding) as client:
            page = (
                client.query(Query("audio_ref", time=time, limit=limit, cursor=cursor))
                if time_projection is None
                else time_projection.page(
                    client,
                    "audio_ref",
                    time,
                    limit,
                    cursor,
                    subject=binding.subject,
                    surface="recording-intervals",
                )
            )
        items = []
        for row in page.items:
            if not isinstance(row, SequentialRecord) or row.data_type != "audio_ref":
                raise GatewayError(503, "storage_unavailable")
            start, end = (
                (row.event_start, row.event_end)
                if time_projection is None
                else time_projection.interval(row)
            )
            items.append(
                {
                    "start": start.isoformat().replace("+00:00", "Z"),
                    "end": end.isoformat().replace("+00:00", "Z"),
                }
            )
        return response({"items": items, "next_cursor": page.next_cursor})

    @app.get("/v1/evidence/search")
    def evidence_search(request: Request):
        binding = authenticated(request)
        values = params(request, {"start", "end", "q", "limit", "cursor"})
        time = evidence.validate_window(values.get("start", ""), values.get("end", ""))
        phrase = values.get("q", "")
        limit = integer(values.get("limit", "10"), maximum=10)
        cursor = values.get("cursor")
        if not 1 <= len(phrase) <= 256 or (
            cursor is not None and not 1 <= len(cursor) <= evidence.MAX_CURSOR_BYTES
        ):
            raise GatewayError(422, "invalid_input")
        # Live credentials on every request; the cursor confers no authorization.
        with remote.client(binding) as client:
            result = evidence.search(client, time, phrase, cursor, limit)
        return response(result)

    @app.get("/v1/week-coverage")
    def week_coverage(request: Request):
        binding = authenticated(request)
        values = params(request, {"days"})
        raw = values.get("days", "").split(",")
        if not 1 <= len(raw) <= 7 or any(item.count("/") != 1 for item in raw):
            raise GatewayError(422, "invalid_input")
        days: list[dict[str, str]] = [
            dict(zip(("start", "end"), item.split("/"), strict=True)) for item in raw
        ]
        ranges = parse_days(days)
        result = (
            remote.week_coverage(binding, days)
            if time_projection is None
            else remote.week_coverage(binding, days, shift=time_projection.coverage_shift())
        )
        if (
            result.keys() != {"slot_seconds", "timeline", "activity"}
            or type(result["slot_seconds"]) is not int
            or result["slot_seconds"] != SLOT_SECONDS
        ):
            raise GatewayError(503, "storage_unavailable")
        for key in ("timeline", "activity"):
            track = result[key]
            if (
                not isinstance(track, dict)
                or track.keys() != {"state", "days"}
                or track["state"] not in ("ready", "partial", "unavailable")
                or not isinstance(track["days"], list)
                or len(track["days"]) != len(ranges)
            ):
                raise GatewayError(503, "storage_unavailable")
            for bits, (start, end) in zip(track["days"], ranges, strict=True):
                size = (int((end - start).total_seconds()) + SLOT_SECONDS - 1) // SLOT_SECONDS
                if track["state"] == "unavailable":
                    size = 0
                if (
                    not isinstance(bits, str)
                    or len(bits) != size
                    or re.fullmatch(r"[01]*", bits) is None
                ):
                    raise GatewayError(503, "storage_unavailable")
        return response(result)

    @app.get("/v1/raw-materials")
    async def raw_materials(request: Request):
        authenticated(request)
        reader = request.scope.get("ear_api.raw_materials")
        if reader is None or "raw_materials" not in catalog:
            raise GatewayError(404, "not_found")
        require_application("raw_materials")
        cursor = params(request, {"before"}).get("before")
        if request.scope["ear_api.body"] or (
            cursor is not None and not re.fullmatch(r"[1-9][0-9]{0,15}", cursor)
        ):
            raise GatewayError(422, "invalid_input")
        before = int(cursor) if cursor is not None else None
        if before is not None and before >= 2**53:
            raise GatewayError(422, "invalid_input")
        try:
            page = await reader(before)
        except Exception as exc:
            if getattr(exc, "code", None) == "forbidden":
                raise GatewayError(403, "forbidden") from None
            raise GatewayError(503, "device_exchange_unavailable") from None
        return response(page)

    @app.get("/v1/source-timeline")
    def source_events(request: Request):
        binding = authenticated(request)
        policy = require_application("sequential_records")
        values = params(
            request,
            {"start", "end", "kind", "collection_channel_id", "source", "limit", "cursor", "view"},
        )
        if not values:
            with remote.client(binding) as client:
                kinds = source_timeline.readable_types(
                    client, client.registry, chat=chat_enabled(policy)
                )
            return response({"kinds": kinds})
        kind = values.get("kind", "")
        source = values.get("collection_channel_id")
        view = values.get("view")
        if view not in (None, "records") or (view and "source" in values):
            raise GatewayError(422, "invalid_input")
        legacy_source = values.get("source")
        if view is None and source is None and legacy_source is None:
            legacy_source = "all"
        if legacy_source is not None and (
            source is not None or not source_timeline.legacy_view.valid_filter(kind, legacy_source)
        ):
            raise GatewayError(422, "invalid_input")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", kind) or (
            source is not None and not source.strip()
        ):
            raise GatewayError(422, "invalid_input")
        if kind in source_timeline.CHAT and not chat_enabled(policy):
            raise GatewayError(404, "not_found")
        time = source_timeline.window(values.get("start", ""), values.get("end", ""))
        limit, cursor = pagination({"limit": str(source_timeline.MAX_PAGE), **values})
        if limit > source_timeline.MAX_PAGE:
            raise GatewayError(422, "invalid_input")
        with remote.client(binding) as client:
            registry = client.registry
            # Storage omits unreadable types from this principal's registry. Never
            # distinguish an undisclosed registration from a nonexistent name.
            if kind not in registry:
                raise GatewayError(403, "forbidden")
            if not source_timeline.registered(registry, kind):
                raise GatewayError(404, "not_found")
            if (
                legacy_source is not None
                and kind in source_timeline.CHAT
                and not (registry.is_core(kind) and registry.writer_of(kind) == "adapter")
            ):
                raise GatewayError(404, "not_found")
            return response(
                source_timeline.page(
                    client,
                    kind,
                    time,
                    source,
                    limit,
                    cursor,
                    projection=time_projection,
                    subject=binding.subject,
                    legacy_source=legacy_source,
                )
            )

    @app.get("/v1/timeline")
    def timeline(request: Request):
        binding = authenticated(request)
        require_application("activity_notes")
        return read_record_list("activity", request, binding)

    @app.get("/v1/records/{data_type}/{record_id}")
    def get_record(data_type: str, record_id: str, request: Request):
        binding = authenticated(request)
        business_type(data_type)
        valid_id(record_id)
        values = params(request, {"version"})
        with remote.client(binding) as client:
            check_relation_type(client, data_type)
            record = (
                client.get_version(record_id, integer(values["version"], maximum=2147483647))
                if "version" in values
                else client.get(record_id)
            )
            if record is None or record.id != record_id or record.data_type != data_type:
                raise GatewayError(404, "not_found")
        return response(record.model_dump(mode="json"))

    @app.get("/v1/records/{data_type}/{record_id}/history")
    def history(data_type: str, record_id: str, request: Request):
        binding = authenticated(request)
        business_type(data_type)
        valid_id(record_id)
        values = params(request, {"after_version", "limit"})
        limit = integer(values.get("limit", "50"))
        after = integer(values.get("after_version", "0"), minimum=0, maximum=2147483647)
        # Freeze current version and pages without reading full history.
        with remote.client(binding) as client, client.snapshot() as reader:
            check_relation_type(reader, data_type)
            current = reader.get(record_id)
            if current is None or current.id != record_id or current.data_type != data_type:
                raise GatewayError(404, "not_found")
            last = min(current.version, after + limit)
            items = []
            for version in range(after + 1, last + 1):
                item = reader.get_version(record_id, version)
                if (
                    item is None
                    or item.id != record_id
                    or item.version != version
                    or item.data_type != current.data_type
                ):
                    raise GatewayError(503, "history_incomplete")
                items.append(item.model_dump(mode="json"))
        return response(
            {"items": items, "next_after_version": last if last < current.version else None}
        )

    @app.post("/v1/feedback")
    def feedback(request: Request):
        binding = authenticated(request)
        params(request, set())
        parsed = FeedbackInput.model_validate(body(request))
        # Validate before upstream I/O; public callers cannot assert execution success.
        parsed.normalized_command()
        with remote.client(binding) as client:
            result = submit_feedback(client, binding, parsed)
        return response(result, 202)

    @app.get("/v1/feedback/{feedback_id}/status")
    def feedback_state(feedback_id: str, request: Request):
        binding = authenticated(request)
        params(request, set())
        valid_id(feedback_id)
        with remote.client(binding) as client:
            result = feedback_status(client, feedback_id)
        return response(result)

    @app.post("/v1/previews/reextract")
    def reextract(request: Request):
        binding = authenticated(request)
        params(request, set())
        interval = Interval.model_validate(body(request))
        with remote.client(binding) as client, client.snapshot() as reader:
            result = preview_reextract(reader, interval)
        return response(result)

    @app.get("/v1/previews/person/{person_id}")
    def person_preview(person_id: str, request: Request):
        binding = authenticated(request)
        params(request, set())
        valid_id(person_id)
        with remote.client(binding) as client, client.snapshot() as reader:
            person = reader.get(person_id)
            if person is None or person.data_type != "person":
                raise GatewayError(404, "not_found")
            count = reader.count(
                Query(relation_for(reader.registry, "person"), where={"target_id": person_id})
            )
        return response(
            {"person_id": person_id, "attributed_records": count, "candidate_identity": None}
        )

    @app.post("/v1/management/requests")
    def manage(request: Request):
        binding = authenticated(request, admin=True)
        params(request, set())
        parsed = ManagementInput.model_validate(body(request))
        result = remote.management(binding, "/v1/management/requests", parsed.payload())
        return response(result, 202)

    @app.post("/v1/management/credentials/{feedback_id}/claim")
    def claim(feedback_id: str, request: Request):
        binding = authenticated(request, admin=True)
        params(request, set())
        valid_id(feedback_id)
        body(request, empty=True)
        result = remote.management(
            binding,
            "/v1/management/credentials/" + feedback_id + "/claim",
            {},
            claim=True,
        )
        return response(result)

    @app.get("/v1/management/results")
    def results(request: Request):
        binding = authenticated(request, admin=True)
        if production_multiuser:
            remote.plugin_directory(binding, limit=1)
        values = params(request, {"limit", "cursor", "module"})
        limit, cursor = pagination(values)
        module = values.get("module")
        if module is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,54}", module) is None:
            raise ValueError("invalid module")
        with remote.client(binding) as client:
            page = client.query(
                Query(
                    "plugin_management_result",
                    limit=limit,
                    cursor=cursor,
                    where={"module": module} if module else {},
                )
            )
        return response(
            {
                "items": [management_result(r) for r in page.items if isinstance(r, SystemRecord)],
                "next_cursor": page.next_cursor,
            }
        )

    @app.get("/v1/management/results/{result_id}")
    def result(result_id: str, request: Request):
        binding = authenticated(request, admin=True)
        if production_multiuser:
            remote.plugin_directory(binding, limit=1)
        params(request, set())
        valid_id(result_id)
        with remote.client(binding) as client:
            record = client.get_system_record(result_id)
        if record is None or record.data_type != "plugin_management_result":
            raise GatewayError(404, "not_found")
        return response(management_result(record))

    @app.get("/v1/management/history/jobs/{job_id}")
    def history_job(job_id: str, request: Request):
        binding = authenticated(request, admin=True)
        if production_multiuser:
            remote.plugin_directory(binding, limit=1)
        params(request, set())
        valid_id(job_id)
        with remote.client(binding) as client:
            result = client.history_job(job_id)
        return response(result)

    @app.get("/v1/actions/{suggestion_id}/execution")
    def execution_status(suggestion_id: str, request: Request):
        binding = authenticated(request)
        params(request, set())
        valid_id(suggestion_id)
        # Never disclose a local journal entry without CURRENT upstream authorization.
        with remote.client(binding) as client:
            record = client.get(suggestion_id)
            if v2_enabled:
                active = current_journal()
                if active is None or trusted_adapter is None:
                    raise JournalUnavailable()
                return response(
                    projection(ExecutionPump(client, active, trusted_adapter), suggestion_id)
                )
        if not isinstance(record, SemanticRecord) or record.data_type != "action_suggestion":
            raise GatewayError(404, "not_found")
        active = current_journal()
        local = (
            journal_status(active, suggestion_id)
            if active is not None
            else {"executor_state": "disabled", "journal_revision": None}
        )
        return response(
            {
                "suggestion_id": suggestion_id,
                "suggestion_version": record.version,
                "suggestion_state": record.payload.get("state"),
                "suggestion_status": record.status,
                **local,
                "execution_enabled": False,
                "verification_enabled": active is not None and trusted_adapter is not None,
                "recovery_protocol": "pending_extraction_collaboration",
                "blocker": PROTOCOL_BLOCKER,
            }
        )

    def advance_execution(suggestion_id: str, request: Request, *, prepare: bool):
        binding = authenticated(request)
        params(request, set())
        valid_id(suggestion_id)
        parsed = (PrepareInput if prepare else PumpInput).model_validate(body(request))
        with remote.client(binding) as client:
            record = client.get(suggestion_id)
            if not isinstance(record, SemanticRecord) or record.data_type != "action_suggestion":
                raise GatewayError(404, "not_found")
            if not v2_enabled:
                raise GatewayError(501, PROTOCOL_BLOCKER)
            active = current_journal()
            if active is None or trusted_adapter is None:
                raise JournalUnavailable()
            service = ExecutionPump(client, active, trusted_adapter)
            with active.lock:
                if isinstance(parsed, PumpInput):
                    pump_once(service, suggestion_id, parsed)
                else:
                    service.prepare(suggestion_id, parsed.expected_version)
                return response(projection(service, suggestion_id), 202)

    @app.post("/v1/actions/{suggestion_id}/prepare")
    def execution_prepare(suggestion_id: str, request: Request):
        return advance_execution(suggestion_id, request, prepare=True)

    @app.post("/v1/actions/{suggestion_id}/pump")
    def execution_pump(suggestion_id: str, request: Request):
        return advance_execution(suggestion_id, request, prepare=False)

    @app.post("/v1/actions/{suggestion_id}/recovery")
    def execution_recovery(suggestion_id: str, request: Request):
        binding = authenticated(request)
        params(request, set())
        valid_id(suggestion_id)
        if settings.execution_action_v2:
            v2_input = RECOVERY_INPUT.validate_python(body(request))
            with remote.client(binding) as client:
                # This request's live identity/grants, never an injected service client.
                record = client.get(suggestion_id)
                if (
                    not isinstance(record, SemanticRecord)
                    or record.data_type != "action_suggestion"
                ):
                    raise GatewayError(404, "not_found")
                if not v2_enabled:
                    raise GatewayError(501, PROTOCOL_BLOCKER)
                active = current_journal()
                if active is None or trusted_adapter is None:
                    raise JournalUnavailable()
                service = ExecutionPump(client, active, trusted_adapter)
                with active.lock:
                    # Read authorization before acknowledgement errors or local state.
                    projection(service, suggestion_id)
                    recover(service, suggestion_id, v2_input)
                    return response(projection(service, suggestion_id), 202)
        parsed = RecoveryInput.model_validate(body(request))
        with remote.client(binding) as client:
            record = client.get(suggestion_id)
        if not isinstance(record, SemanticRecord) or record.data_type != "action_suggestion":
            raise GatewayError(404, "not_found")
        if parsed.operation == "retry" and not parsed.acknowledge_duplicate_risk:
            raise GatewayError(409, "duplicate_risk_confirmation_required")
        if parsed.operation == "verify":
            active = current_journal()
            if active is not None and trusted_adapter is not None:
                # Use THIS request's reauthenticated storage client, not the injected
                # service's long-lived client. This legacy path only calls lookup().
                with remote.client(binding) as client:
                    service = ExecutionService(client, active, trusted_adapter)
                    service.verify(suggestion_id, parsed.expected_revision)
                    return response(
                        {"suggestion_id": suggestion_id, **service.status(suggestion_id)}
                    )
        # Without explicit v2 opt-in, legacy confirmation/retry remains disabled.
        raise GatewayError(501, PROTOCOL_BLOCKER)

    @app.get("/v1/plugins")
    def plugins(request: Request):
        binding = authenticated(request, admin=True)
        values = params(request, {"limit", "after"})
        limit = integer(values.get("limit", "50"))
        after = values.get("after", "")
        if after and re.fullmatch(r"[a-z][a-z0-9_]{0,54}", after) is None:
            raise ValueError("invalid module")
        return response(remote.plugin_directory(binding, limit=limit, after=after))

    if center is not None:

        @app.get("/v1/module-center")
        def list_modules(request: Request):
            binding = authenticated(request, admin=True)
            params(request, set())
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            enabled: dict[str, bool] = {}
            if settings.authenticated_module_center:
                # Local broker has no Storage identity of its own. Never contact
                # it until Storage verifies the caller's current admin grant.
                remote.plugin_directory(binding, limit=1)
            if external_ids:
                # Presentation is local; launch status is observed, and only Storage
                # is authoritative about which external identities are enabled.
                cursor = ""
                for _ in range(4):
                    page = remote.plugin_directory(binding, limit=100, after=cursor)
                    enabled.update(
                        {
                            item["module"]: item["enabled"]
                            for item in page["items"]
                            if item["module"] in external_ids
                        }
                    )
                    next_cursor = page["next_after"]
                    if next_cursor is None or enabled.keys() >= external_ids:
                        break
                    cursor = next_cursor
            return response(
                center.list_modules(
                    recording_configured=intake is not None,
                    location_configured=location is not None,
                    plugin_enabled=enabled,
                )
            )

    if center is not None and settings.module_center_directory is not None:

        @app.put("/v1/module-center/{module_id}")
        def set_module(module_id: ModuleId, request: Request):
            binding = authenticated(request, admin=True)
            params(request, set())
            if (module_id == "recording_upload" and intake is None) or (
                module_id == "location_upload" and location is None
            ):
                raise GatewayError(404, "not_found")
            desired = ModuleControl.model_validate(body(request))
            if settings.authenticated_module_center:
                remote.plugin_directory(binding, limit=1)
            return response(center.set(module_id, desired))

    # Never expose central settings in loopback no-auth mode, even for its admin.
    if settings.module_settings_file is not None and not settings.test_no_auth:
        module_settings = ModuleSettingsStore(settings.module_settings_file)

        def module_settings_admin(request: Request) -> None:
            binding = authenticated(request, admin=True)
            params(request, set())
            # /identity alone does not prove the binding still has Storage admin rights.
            remote.plugin_directory(binding, limit=1)

        @app.get("/v1/settings/modules")
        def list_module_settings(request: Request):
            module_settings_admin(request)
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            return response({"modules": module_settings.list_modules()})

        @app.get("/v1/settings/modules/{module_id}")
        def get_module_settings(module_id: str, request: Request):
            module_settings_admin(request)
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            return response(module_settings.get(module_id))

        @app.put("/v1/settings/modules/{module_id}")
        def put_module_settings(module_id: str, request: Request):
            module_settings_admin(request)
            # The closed update envelope carries no authority. Declared value
            # names may include e.g. api_key, but it must be a credential reference.
            desired = ModuleSettingsChange.model_validate(body(request, authority=False))
            return response(module_settings.update(module_id, desired))

    def settings_actor(request: Request) -> Binding:
        binding = authenticated(request, session=True)
        params(request, set())
        if binding.role == "admin":
            remote.plugin_directory(binding, limit=1)
        else:
            with remote.client(binding):
                pass
        return binding

    if account_controls is not None:
        controls = account_controls
        if managed_materials_root is not None:
            from ear_api.managed_material_http import register_managed_materials

            assert production_multiuser and managed_subject is not None
            register_managed_materials(
                app,
                root=managed_materials_root,
                subject=managed_subject,
                controls=controls,
                catalog=catalog,
                authenticated=authenticated,
                remote=remote,
            )

        def control_row(module_id: str, policy: PolicySnapshot, *, detail: bool = False) -> dict:
            installed = catalog.get(module_id)
            if installed is None:
                raise GatewayError(404, "not_found")
            ready = reason = None
            if policy.account is not None:
                if policy.conflicted(module_id):
                    ready, reason = False, "configuration_conflict"
                elif policy.blockers(module_id):
                    ready, reason = False, "dependency_unavailable"
                elif module_id == "recording_upload":
                    ready = intake is not None and intake.processing_ready()
                    reason = (
                        "runtime_not_configured"
                        if intake is None
                        else "worker_ready"
                        if ready
                        else "runtime_not_ready"
                    )
                elif module_id == "location_upload":
                    ready = location is not None
                    reason = "admission_configured" if ready else "runtime_not_configured"
                elif installed.manifest.metadata.category == "application":
                    ready = installed.web_view() is not None
                    reason = "view_available" if ready else "runtime_not_configured"
                else:
                    ready, reason = False, "runtime_not_observed"
            return controls.row(module_id, policy, detail=detail, ready=ready, reason=reason)

        @app.get(MODULE_CONTROLS)
        def list_account_controls(request: Request):
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            operator = settings_actor(request).role == "admin"
            current = controls.snapshot(operator=operator)
            return response(
                {
                    "scope": "global" if operator else "account",
                    "modules": [control_row(key, current) for key in catalog],
                }
            )

        @app.get(MODULE_CONTROLS + "/{module_id}")
        def get_account_control(module_id: str, request: Request):
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            operator = settings_actor(request).role == "admin"
            return response(
                {
                    "scope": "global" if operator else "account",
                    **control_row(module_id, controls.snapshot(operator=operator), detail=True),
                }
            )

        @app.put(MODULE_CONTROLS + "/{module_id}")
        def put_account_control(module_id: str, request: Request):
            operator = settings_actor(request).role == "admin"
            if module_id not in catalog:
                raise GatewayError(404, "not_found")
            desired = ModulePreference.model_validate(body(request))
            updated = controls.update(module_id, desired, operator=operator)
            return response(
                {
                    "scope": "global" if operator else "account",
                    **control_row(module_id, updated, detail=True),
                }
            )

    if account_model is not None:
        personal_model = account_model

        @app.get(ACCOUNT_MODEL)
        def get_account_model(request: Request):
            binding = authenticated(request)
            params(request, set())
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            with remote.client(binding):
                return response(personal_model.read())

        @app.put(ACCOUNT_MODEL)
        def put_account_model(request: Request):
            binding = authenticated(request)
            params(request, set())
            desired = parse_account_model_change(
                body(request, authority=False, max_text_length=ACCOUNT_MODEL_MAX_TEXT)
            )
            with remote.client(binding):
                return response(personal_model.update(desired))

    @app.get("/v1/settings/navigation")
    def settings_navigation(request: Request):
        params(request, set())
        if request.scope["ear_api.body"]:
            raise GatewayError(422, "invalid_input")
        # Present only the authenticated scope's settings. The legacy production
        # navigation is intentionally unchanged unless account policy is enabled.
        actor = None
        if account_controls is not None:
            actor = settings_actor(request)
        elif production_multiuser:
            with remote.client(authenticated(request)):
                pass
        items = []
        if (selection is not None and (actor is None or actor.role == "admin")) or (
            account_model is not None and (actor is None or actor.role == "user")
        ):
            items.append({"id": "model-gateway", "label": "大模型调用"})
        if center is not None or account_controls is not None:
            items.extend(
                [
                    {"id": "collection-modules", "label": "采集渠道管理"},
                    {"id": "preprocessing-modules", "label": "预处理模块管理"},
                    {"id": "application-modules", "label": "应用管理"},
                ]
            )
        groups: list[dict] = [{"id": "core", "label": "核心", "items": items}] if items else []
        if static_dir is not None:
            for category, label in (
                ("preprocessing", "预处理模块设置"),
                ("application", "应用设置"),
            ):
                configured = [
                    item
                    for installed in catalog.values()
                    if installed.manifest.metadata.category == category
                    and (item := installed.settings_item()) is not None
                ]
                if configured:
                    groups.append(
                        {"id": f"{category}-settings", "label": label, "items": configured}
                    )
        return response({"groups": groups})

    if selection is not None:

        def model_admin(request: Request) -> Binding:
            binding = authenticated(request, admin=True)
            if request.scope["query_string"]:
                raise GatewayError(422, "invalid_input")
            return binding

        @app.get("/v1/settings/model")
        def get_model_settings(request: Request):
            binding = model_admin(request)
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            # /v1/identity alone may expose only the module. This read also
            # verifies the binding's current storage-side admin authority.
            remote.plugin_directory(binding, limit=1)
            try:
                return response(selection.read().model_dump())
            except ModelSettingsUnavailable:
                raise GatewayError(503, "model_settings_unavailable") from None

        @app.put("/v1/settings/model")
        def put_model_settings(request: Request):
            binding = model_admin(request)
            desired = ModelSelection.model_validate(body(request))
            remote.plugin_directory(binding, limit=1)
            try:
                return response(selection.update(desired).model_dump())
            except ModelSettingsConflict:
                raise GatewayError(409, "model_settings_conflict") from None
            except ModelSettingsUnavailable:
                raise GatewayError(503, "model_settings_unavailable") from None

    if static_dir is not None:

        @app.get("/v1/web-views")
        def web_views(request: Request):
            params(request, set())
            if request.scope["ear_api.body"]:
                raise GatewayError(422, "invalid_input")
            # Configured upload APIs still use their own owner and admission checks.
            if production_multiuser:
                with remote.client(authenticated(request)):
                    pass
            modules = []
            policy = account_controls.snapshot() if account_controls is not None else None
            for module_id, installed in catalog.items():
                if policy is not None:
                    if (
                        not policy_enabled(module_id, policy)
                        or (module_id == "recording_upload" and not recording_enabled(policy))
                        or (module_id == "location_upload" and not location_enabled(policy))
                    ):
                        continue
                elif (module_id == "recording_upload" and intake is None) or (
                    module_id == "location_upload" and location is None
                ):
                    continue
                if (item := installed.web_view()) is not None:
                    modules.append(item)
            return response({"modules": modules})

        @app.get("/", include_in_schema=False)
        def web_home() -> Response:
            return RedirectResponse("/results/", status_code=307)

        if intake is not None:
            app.mount(
                "/recording-upload",
                # Keep owner history reachable when admission is paused. The
                # POST endpoint still independently enforces current policy.
                _FlatPageFiles(
                    Path(__file__).with_name("recording_page"),
                    page="recording-upload",
                    recording_module=catalog.get("recording_upload"),
                ),
                name="recording-upload",
            )
        location_page = static_dir / "location-upload.html"
        if location is not None and location_page.is_file():
            # Keep the page/receipt viewer reachable when admission is disabled.
            app.mount(
                "/location-upload",
                _FlatPageFiles(static_dir, page="location-upload"),
                name="location-upload",
            )

        def results_module_asset(request: Request) -> Response:
            # Handle malformed nested paths here too: the flat static mount
            # normalizes paths, and must not reinterpret them as shell files.
            module_id, _, filename = request.path_params["asset_path"].partition("/")
            installed = assets.get(module_id)
            if installed is not None and installed.frozen_assets is not None:
                if filename not in installed.frozen_assets:
                    raise GatewayError(404, "not_found")
                return Response(
                    installed.frozen_assets[filename],
                    media_type="text/javascript" if filename.endswith(".js") else "text/css",
                )
            path = installed.asset_file(filename) if installed is not None else None
            if path is None:
                raise GatewayError(404, "not_found")
            return FileResponse(
                path, media_type="text/javascript" if path.suffix == ".js" else "text/css"
            )

        # Isolate the GET/HEAD namespace before the flat-page mount.
        # Assets use the same-origin static boundary, not bearer-authenticated APIs.
        app.mount(
            "/results/module-assets",
            Router(routes=[Route("/{asset_path:path}", results_module_asset)]),
            name="results-module-assets",
        )
        app.mount(
            "/results",
            _FlatPageFiles(static_dir, page="results"),
            name="results",
        )
        app.mount("/plugins", _FlatPageFiles(static_dir, page="plugin-admin"), name="plugins")
        if center is not None:

            @app.get("/modules/", include_in_schema=False)
            def module_center_home() -> Response:
                return RedirectResponse(
                    "/results/?view=settings&item=preprocessing-modules", status_code=307
                )

        app.mount("/workspace", _FlatPageFiles(static_dir, page="workspace"), name="workspace")

        @app.get("/settings/", include_in_schema=False)
        @app.get("/model-settings/", include_in_schema=False)
        def settings_home(request: Request) -> Response:
            item = request.query_params.get("item")
            query = {"view": "settings"}
            if item == "model-gateway" or (
                center is not None
                and item in {"collection-modules", "preprocessing-modules", "application-modules"}
            ):
                query["item"] = item
            return RedirectResponse("/results/?" + urlencode(query), status_code=307)

        app.mount("/settings", _FlatPageFiles(static_dir, page="settings"), name="settings")
        app.mount(
            "/model-settings",
            _FlatPageFiles(static_dir, page="model-settings"),
            name="model-settings",
        )
    return app
