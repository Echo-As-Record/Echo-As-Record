"""HTTP wire-v1 boundary: closed commands, fresh authentication, sanitized failures.

No direct admin CRUD, DSN discovery, implicit migration, request-header/body logging or
cached principals. Sync endpoints run in FastAPI's worker pool, not the event loop.
"""

from __future__ import annotations

import asyncio
import re
import threading
from contextlib import asynccontextmanager, suppress
from typing import Any, cast

import psycopg
from ear_contracts import is_id
from ear_storage_client import InvalidRequest, ModelBodyPolicy, PermissionDenied
from ear_storage_client.consumer_wire import (
    ConsumerRequest,
    DeliveryCommand,
    RegisterConsumer,
    ReplayCommand,
)
from ear_storage_client.engine import canonical_json
from ear_storage_client.preflight import LLMCallPreflight
from ear_storage_client.remote_errors import DeliveryExpired
from ear_storage_client.wire import (
    SnapshotRequest,
    check_keys,
    decode_read,
    decode_request,
    encode_read_result,
    encode_result,
    load_json,
)
from fastapi import FastAPI, Request
from fastapi.responses import Response
from pydantic import ValidationError
from starlette.types import ASGIApp, Receive, Scope, Send

from ear_storage.auth import AuthenticationError
from ear_storage.consumer_broker import ConsumerUnavailable
from ear_storage.consumers import ConsumerPolicy
from ear_storage.health import HealthProbe
from ear_storage.location_upload import LocationUploadConflict, LocationUploadPolicy
from ear_storage.recording_publish import RecordingPublishPolicy
from ear_storage.relay import RelayConfig
from ear_storage.schema import ProjectionLimit, SchemaMismatch
from ear_storage.service import StorageService
from ear_storage.snapshots import SnapshotUnavailable
from ear_storage.source_evidence import EvidenceRevisionConflict, SourceEvidencePolicy
from ear_storage.week_coverage import parse_days, parse_shift


def json_response(value: Any, status: int = 200) -> Response:
    return Response(
        canonical_json(value),
        status_code=status,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def failure(status: int, code: str, message: str) -> Response:
    response = json_response({"code": code, "message": message, "details": {}}, status)
    if status == 401:
        response.headers["WWW-Authenticate"] = "Bearer"
    return response


class BoundaryMiddleware:
    """Bound body memory BEFORE JSON parsing, including absent/lying Content-Length.

    Reading and buffering are capped incrementally; slow uploads have a total deadline.
    Exceptions never reach Uvicorn's traceback logger (SQL/DSN could be in diagnostics).
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int, body_timeout: float) -> None:
        self.app, self.limit, self.timeout = app, max_body_bytes, body_timeout

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def safe_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                message["headers"] = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"
                ] + [(b"cache-control", b"no-store")]
            await send(message)

        try:
            chunks = bytearray()
            async with asyncio.timeout(self.timeout):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(chunks) + len(chunk) > self.limit:
                        raise ProjectionLimit
                    chunks.extend(chunk)
                    if not message.get("more_body", False):
                        break
            scope["ear.body"] = bytes(chunks)
            await self.app(scope, receive, safe_send)
            return
        except DeliveryExpired:
            error = failure(409, "delivery_expired", "delivery expired")
        except SnapshotUnavailable:
            error = failure(410, "snapshot_unavailable", "snapshot unavailable")
        except AuthenticationError:
            error = failure(401, "unauthenticated", "invalid credentials")
        except PermissionDenied:
            error = failure(403, "forbidden", "access denied")
        except ProjectionLimit:
            error = failure(413, "resource_limit", "resource limit exceeded")
        except (InvalidRequest, ValidationError):
            error = failure(422, "invalid_input", "invalid request")
        except TimeoutError:
            error = failure(408, "request_timeout", "request body timed out")
        except (
            psycopg.OperationalError,
            psycopg.InterfaceError,
            SchemaMismatch,
            ConsumerUnavailable,
        ):
            error = failure(503, "unavailable", "storage unavailable")
        except Exception:
            error = failure(500, "internal_error", "storage request failed")
        if not started:
            await error(scope, receive, safe_send)


def create_app(
    service: StorageService,
    *,
    max_body_bytes: int = 8 * 1024 * 1024,
    body_timeout: float = 15.0,
    health_probe: HealthProbe | None = None,
) -> FastAPI:
    if type(max_body_bytes) is not int or max_body_bytes < 1 or not 0 < body_timeout <= 120:
        raise ValueError("invalid HTTP resource limits")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BoundaryMiddleware, max_body_bytes=max_body_bytes, body_timeout=body_timeout)

    @app.get("/health/live")
    def live():
        return json_response({"status": "alive"})

    @app.get("/health/ready")
    def ready():
        healthy = health_probe is not None and health_probe.ready()
        # This is storage readiness, NOT a claim that all Ear modules/workers are up.
        return json_response(
            {"status": "ready" if healthy else "unavailable"}, 200 if healthy else 503
        )

    def bearer_token(request: Request) -> str:
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", headers[0]) is None:
            raise AuthenticationError("invalid credentials")
        return headers[0][7:]

    def authenticated(request: Request):
        token = bearer_token(request)
        client = service.client(token)
        # Pre-authentication also keeps revoked snapshot credentials at HTTP 401;
        # the service's generic 410 still hides missing/foreign/expired lease IDs.
        module = client.module
        return token, client, module

    @app.get("/v1/identity")
    def identity(request: Request):
        _token, _client, module = authenticated(request)
        return json_response({"codec": 1, "module": module})

    @app.get("/v1/recording-publish/identity")
    def recording_publish_identity(request: Request):
        client = service.client(bearer_token(request))
        client.require_recording_publish_identity()
        return json_response({"codec": 1, "scope": "recording_publish"})

    @app.post("/v1/recording-publish/receipt")
    def recording_publish_receipt(request: Request):
        client = service.client(bearer_token(request))
        data = load_json(request.scope["ear.body"])
        check_keys(data, {"request_id", "fingerprint"})
        proof = client.recording_receipt(data.get("request_id"), data.get("fingerprint"))
        return json_response({"codec": 1, "proof": proof})

    @app.post("/v1/extraction/manual-feedback-event")
    def manual_feedback_event(request: Request):
        client = service.client(bearer_token(request))
        body = load_json(request.scope["ear.body"])
        check_keys(body, {"feedback_id"})
        event = client.manual_feedback_event(body.get("feedback_id"))
        return json_response(
            {"codec": 1, "event": event.model_dump(mode="json") if event else None}
        )

    @app.get("/v1/registry")
    def registry(request: Request):
        _token, client, _module = authenticated(request)
        value, mode = client.registry_metadata()
        return json_response(
            {
                "codec": 1,
                "registry": value.to_json(),
                "core_types": sorted(value.core_types),
                "attribution_profile": mode,
            }
        )

    @app.post("/v1/llm/call-id-check")
    def llm_call_id_check(request: Request):
        _token, client, module = authenticated(request)
        if module != "llm_gateway":
            raise PermissionDenied("access denied")
        body = load_json(request.scope["ear.body"])
        if not isinstance(body, dict) or set(body) != {"call_id"} or not is_id(body["call_id"]):
            raise InvalidRequest("invalid call id check")
        return json_response({"occupied": client.call_id_occupied(body["call_id"])})

    @app.post("/v1/llm/preflight")
    def llm_preflight(request: Request):
        _token, client, _module = authenticated(request)
        call = LLMCallPreflight.model_validate(load_json(request.scope["ear.body"]))
        return json_response(client.preflight_llm_call(call).model_dump(mode="json"))

    @app.get("/v1/scheduler/state")
    def scheduler_state(request: Request):
        _token, client, module = authenticated(request)
        if module != "dependency":
            raise PermissionDenied("access denied")
        if request.query_params or request.scope["ear.body"]:
            raise InvalidRequest("scheduler state takes no parameters")
        return json_response(client.scheduler_state())

    @app.get("/v1/management/plugins")
    def plugin_directory(request: Request):
        _token, client, _module = authenticated(request)
        pairs = list(request.query_params.multi_items())
        values = dict(pairs)
        if len(pairs) != len(values) or not set(values) <= {"limit", "after"}:
            raise InvalidRequest("invalid directory pagination")
        raw_limit = values.get("limit", "50")
        if re.fullmatch(r"[0-9]{1,3}", raw_limit) is None:
            raise InvalidRequest("invalid directory pagination")
        return json_response(
            {
                "codec": 1,
                **client.list_plugin_directory(limit=int(raw_limit), after=values.get("after", "")),
            }
        )

    @app.post("/v1/management/requests")
    def management_request(request: Request):
        from ear_storage.management import submit
        from ear_storage.management_input import ManagementInput

        _token, client, _module = authenticated(request)
        body = ManagementInput.model_validate(load_json(request.scope["ear.body"]))
        return json_response(submit(client, body), 202)

    @app.post("/v1/management/credentials/{feedback_id}/claim")
    def credential_claim(feedback_id: str, request: Request):
        from ear_storage.credentials import claim_credentials

        _token, client, _module = authenticated(request)
        if request.scope["ear.body"] not in (b"", b"{}"):
            raise InvalidRequest("claim takes no parameters")
        issued = claim_credentials(client, feedback_id)
        return json_response({"principal_id": issued.principal_id, "token": issued.token})

    @app.post("/v1/history/reevaluations/list")
    def history_reevaluations(request: Request):
        _token, client, _module = authenticated(request)
        body = load_json(request.scope["ear.body"])
        check_keys(body, {"job_id", "limit", "cursor"})
        return json_response(client.list_history_reevaluations(**body))

    @app.post("/v1/history/jobs/{job_id}/requests")
    def history_attach(job_id: str, request: Request):
        _token, client, _module = authenticated(request)
        body = load_json(request.scope["ear.body"])
        check_keys(body, {"item_id", "request_event_id"})
        return json_response(
            client.attach_history_request(job_id, body.get("item_id"), body.get("request_event_id"))
        )

    @app.post("/v1/history/jobs/{job_id}/assignments/claim")
    def history_assignment_claim(job_id: str, request: Request):
        _token, client, _module = authenticated(request)
        body = load_json(request.scope["ear.body"])
        check_keys(body, {"consumer"})
        return json_response(client.claim_history_assignment(job_id, consumer=body.get("consumer")))

    @app.get("/v1/history/jobs/{job_id}")
    def history_job(job_id: str, request: Request):
        from ear_storage.history import job_status

        _token, client, _module = authenticated(request)
        return json_response(job_status(client, job_id))

    @app.post("/v1/history/jobs/{job_id}/claim")
    def history_claim(job_id: str, request: Request):
        from ear_storage.history_execution import claim

        _token, client, _module = authenticated(request)
        if request.scope["ear.body"] not in (b"", b"{}"):
            raise InvalidRequest("claim takes no parameters")
        return json_response(claim(client, job_id))

    @app.post("/v1/history/jobs/{job_id}/commit")
    def history_commit(job_id: str, request: Request):
        from ear_storage.history_execution import commit

        _token, client, _module = authenticated(request)
        return json_response(commit(client, job_id, load_json(request.scope["ear.body"])))

    @app.post("/v1/source-evidence")
    def source_evidence(request: Request):
        client = service.client(bearer_token(request))
        try:
            channel_headers = request.headers.getlist("x-ear-source-channel")
            if len(channel_headers) > 1:
                raise InvalidRequest("invalid source channel assertion")
            receipt = client.submit_source_evidence(
                request.scope["ear.body"],
                expected_channel=channel_headers[0] if channel_headers else None,
            )
        except EvidenceRevisionConflict:
            return failure(409, "evidence_revision_conflict", "source evidence revision conflicts")
        return json_response(receipt, 201 if receipt["outcome"] == "written" else 200)

    @app.post("/v1/location-intake")
    def submit_location(request: Request):
        if request.scope["query_string"] or request.headers.getlist("content-type") != [
            "application/json"
        ]:
            raise InvalidRequest("invalid location intake request")
        client = service.client(bearer_token(request))
        try:
            receipt, created = client.submit_location_upload(request.scope["ear.body"])
        except LocationUploadConflict:
            return failure(409, "location_upload_conflict", "location intake conflict")
        return json_response(receipt, 201 if created else 200)

    @app.get("/v1/location-intake")
    @app.get("/v1/location-intake/{identifier}")
    def read_locations(request: Request, identifier: str | None = None):
        if request.scope["query_string"] or request.scope["ear.body"]:
            raise InvalidRequest("invalid location intake request")
        client = service.client(bearer_token(request))
        try:
            result = client.read_location_uploads(identifier)
        except LocationUploadConflict:
            return failure(503, "unavailable", "location receipt could not be verified")
        return (
            json_response(result) if result is not None else failure(404, "not_found", "not found")
        )

    @app.post("/v1/batches")
    def batches(request: Request):
        # The write method authenticates under the admission gate. Do not use
        # the generic module identity, including for a scoped publish replay.
        client = service.client(bearer_token(request))
        data = load_json(request.scope["ear.body"])
        check_keys(data, {"codec", "request_id", "context", "ops"})
        request_id = data.get("request_id")
        if not is_id(request_id):
            raise InvalidRequest("invalid request id")
        data.pop("request_id")
        ops, context = decode_request(canonical_json(data))
        result = client.write(ops, context, request_id=request_id)
        return Response(encode_result(result), media_type="application/json")

    @app.post("/v1/coverage/week")
    def week_coverage(request: Request):
        _token, client, module = authenticated(request)
        data = load_json(request.scope["ear.body"])
        check_keys(data, {"days", "include_chat", "shift"})
        if type(data.get("include_chat")) is not bool:
            raise InvalidRequest("invalid coverage request")
        if data.get("shift") is not None and module != "api":
            raise PermissionDenied("effective-time projection requires the API module")
        days = parse_days(data.get("days"))
        try:
            return json_response(
                client.week_coverage(days, data["include_chat"], parse_shift(data.get("shift")))
            )
        except psycopg.errors.QueryCanceled:
            return failure(503, "unavailable", "storage unavailable")

    @app.post("/v1/read")
    def read(request: Request):
        token, client, _module = authenticated(request)
        parsed, args = decode_read(request.scope["ear.body"])
        reader = (
            client
            if parsed.snapshot_id is None
            else service.read_snapshot(token, parsed.snapshot_id)
        )
        result = getattr(reader, parsed.method.value)(**args)
        return Response(encode_read_result(parsed.method, result), media_type="application/json")

    @app.post("/v1/snapshots")
    def snapshot(request: Request):
        _token, client, _module = authenticated(request)
        data = load_json(request.scope["ear.body"])
        if not isinstance(data, dict) or type(data.get("codec")) is not int:
            raise InvalidRequest("invalid snapshot request")
        parsed = SnapshotRequest.model_validate_json(canonical_json(data))
        lease = client.create_snapshot(ttl_seconds=parsed.ttl_seconds, profile=parsed.profile)
        return json_response({"codec": 1, "lease": lease.to_json()})

    @app.delete("/v1/snapshots/{snapshot_id}")
    def release(snapshot_id: str, request: Request):
        token, _client, _module = authenticated(request)
        service.release_snapshot(token, snapshot_id)
        return json_response({"codec": 1, "released": True})

    @app.post("/v1/consumers/{operation}")
    def consumer_command(operation: str, request: Request):
        token, _client, _module = authenticated(request)
        models = {
            "register": RegisterConsumer,
            "fetch": ConsumerRequest,
            "ack": DeliveryCommand,
            "nack": DeliveryCommand,
            "deadletters": ConsumerRequest,
            "replay": ReplayCommand,
        }
        model = models.get(operation)
        if model is None:
            raise InvalidRequest("unknown consumer command")
        data = load_json(request.scope["ear.body"])
        if not isinstance(data, dict) or type(data.get("codec")) is not int:
            raise InvalidRequest("invalid consumer command")
        parsed = model.model_validate(data)
        consumers = getattr(service, "consumers", None)
        if consumers is None:
            raise ConsumerUnavailable("consumer broker not configured")
        if operation in {"ack", "nack"}:
            assert isinstance(parsed, DeliveryCommand)
            result = consumers.finish(token, parsed, nack=operation == "nack")
        else:
            result = getattr(consumers, operation)(token, parsed)
        return json_response(result)

    return app


def create_app_from_dsn(
    dsn: str,
    *,
    relay_config: RelayConfig | None = None,
    consumer_policy: ConsumerPolicy | None = None,
    model_body_policy: ModelBodyPolicy | None = None,
    source_evidence_policy: SourceEvidencePolicy | None = None,
    location_upload_policy: LocationUploadPolicy | None = None,
    recording_publish_policy: RecordingPublishPolicy | None = None,
    **kwargs: Any,
) -> FastAPI:
    """Deployment-only composition; never reads .env or exposes configuration."""

    class DeferredService:
        # PostgresStorage validates the schema in its constructor. Defer this until
        # a business request, so liveness stays reachable during DB outages/init.
        def __init__(self) -> None:
            self.instance: StorageService | None = None
            self.lock = threading.Lock()

        def __getattr__(self, name: str) -> Any:
            with self.lock:
                if self.instance is None:
                    self.instance = StorageService(
                        dsn,
                        relay_config=relay_config,
                        consumer_policy=consumer_policy,
                        model_body_policy=model_body_policy,
                        source_evidence_policy=source_evidence_policy,
                        location_upload_policy=location_upload_policy,
                        recording_publish_policy=recording_publish_policy,
                    )
            return getattr(self.instance, name)

    from ear_storage.indexes import maintain

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(maintain(dsn))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    app = create_app(
        cast(StorageService, DeferredService()),
        health_probe=HealthProbe(dsn, relay_config),
        **kwargs,
    )
    app.router.lifespan_context = lifespan
    return app
