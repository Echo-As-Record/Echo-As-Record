"""Fixed-binding HTTP handoff to the owner-side interaction queue."""

from __future__ import annotations

import re
from typing import Any

from ear_module_sdk.interactions import (
    InteractionCapacity,
    InteractionConflict,
    InteractionUnavailable,
    ModuleInteractions,
)
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from ear_api.boundary import Boundary, failure, response
from ear_api.config import Settings, Token
from ear_api.interaction_paths import InteractionPaths
from ear_api.models import decode_json_object
from ear_api.module_manifests import InstalledCatalog
from ear_api.module_web_paths import MODULE_ID
from ear_api.upstream import GatewayError

CLAIM = "/v1/module-worker/claim"
COMPLETE = "/v1/module-worker/complete"
WORKER_PATHS = frozenset({CLAIM, COMPLETE})


class InteractionWorker(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(strict=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    module_id: str = Field(strict=True, pattern=rf"^{MODULE_ID}$")
    token: Token = Field(repr=False)

    @field_validator("token")
    @classmethod
    def valid_token(cls, value: Token) -> Token:
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", value.get_secret_value()) is None:
            raise ValueError("invalid worker credential configuration")
        return value


class _Completion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    request_id: str = Field(min_length=36, max_length=36, repr=False)
    claim_id: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    result: dict[str, Any] | None = Field(repr=False)


def _store(paths: InteractionPaths, worker: InteractionWorker) -> ModuleInteractions:
    path = paths.module(worker.subject, worker.module_id)
    if path is None:
        raise InteractionUnavailable("store_unavailable")
    return ModuleInteractions(path)


def validate_worker_provisioning(
    catalog: InstalledCatalog, paths: InteractionPaths, workers: tuple[InteractionWorker, ...]
) -> None:
    for worker in workers:
        installed = catalog.get(worker.module_id)
        if installed is None or not installed.external:
            raise ValueError("worker requires a catalog interaction module with jobs")
        interaction = installed.manifest.interaction
        if interaction is None or interaction.job_fields is None:
            raise ValueError("worker requires a catalog interaction module with jobs")
        try:
            # Verify owner provisioning and SDK format without initializing or claiming.
            _store(paths, worker).settings()
        except (GatewayError, InteractionUnavailable):
            raise ValueError("worker requires a provisioned interaction store") from None


def _check_public_result(result: dict[str, Any] | None, token: str, claim_id: str) -> None:
    # Catch accidental copies of this call's secrets before they become browser data.
    # Workers remain responsible for returning only caller-visible application data.
    pending: list[Any] = [result]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and (token in value or claim_id in value):
            raise ValueError("credential material in result")


def worker_endpoint(
    settings: Settings, paths: InteractionPaths, worker: InteractionWorker
) -> ASGIApp:
    """Create an endpoint reached only by the matching worker bearer in preview dispatch."""

    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if path not in WORKER_PATHS:
            raise GatewayError(404, "not_found")
        if scope["method"] != "POST":
            error = failure(405, "method_not_allowed")
            error.headers["Allow"] = "POST"
            await error(scope, receive, send)
            return
        if scope["query_string"]:
            raise GatewayError(422, "invalid_input")
        if Headers(scope=scope).get("content-type", "").split(";", 1)[0] != "application/json":
            raise GatewayError(415, "json_required")
        envelope = decode_json_object(scope["ear_api.body"].decode("utf-8"))

        def operate() -> dict[str, Any] | None:
            try:
                if path == CLAIM:
                    if envelope:
                        raise ValueError("empty object required")
                    return _store(paths, worker).claim_remote()
                data = _Completion.model_validate(envelope)
                _check_public_result(data.result, worker.token.get_secret_value(), data.claim_id)
                return _store(paths, worker).complete_remote(
                    data.request_id, data.claim_id, data.result
                )
            except InteractionConflict:
                raise GatewayError(409, "claim_denied") from None
            except InteractionCapacity:
                raise GatewayError(409, "json_too_large") from None
            except InteractionUnavailable:
                raise GatewayError(503, "store_unavailable") from None

        value = await run_in_threadpool(operate)
        await response(value)(scope, receive, send)

    # The SDK supplies result JSON type/depth/UTF-8/serialized-byte limits. Keep
    # the shared transport limits without imposing ordinary business field rules.
    return Boundary(handle, settings, preflight_json=False)
