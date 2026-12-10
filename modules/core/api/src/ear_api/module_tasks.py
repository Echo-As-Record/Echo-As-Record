"""Private module tasks: fixed caller bindings, admission, and isolated HTTP dispatch.

No request may select a subject or a module. Preview and production share the
credential boundary but use different, mutually exclusive queues and payloads.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ear_module_sdk.interactions import (
    InteractionCapacity,
    InteractionConflict,
    InteractionUnavailable,
    ModuleInteractions,
)
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls
from ear_api.boundary import VERIFIED_EXTERNAL_ORIGIN, Boundary, failure, response
from ear_api.config import Settings, Token
from ear_api.dynamic_accounts import UNAVAILABLE, DynamicAccounts
from ear_api.interaction_paths import InteractionPaths
from ear_api.models import decode_json_object, load_json_object
from ear_api.module_manifests import InstalledCatalog
from ear_api.module_web_paths import MODULE_ID
from ear_api.upstream import GatewayError

_CLAIM = "/v1/module-tasks/claim"
_COMPLETE = "/v1/module-tasks/complete"
_PREVIEW = frozenset({_CLAIM, _COMPLETE})
_PRIVATE = _PREVIEW | {"/v1/module-tasks/permit", "/v1/module-tasks/settings"}


class InteractionCaller(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(strict=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    module_id: str = Field(strict=True, pattern=rf"^{MODULE_ID}$")
    token: Token = Field(repr=False)

    @field_validator("token")
    @classmethod
    def valid_token(cls, value: Token) -> Token:
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", value.get_secret_value()) is None:
            raise ValueError("invalid caller credential configuration")
        return value


class ManagedModuleCaller(InteractionCaller):
    permit_only: bool = Field(strict=True)


def _claim_ticket(caller: ManagedModuleCaller, signer: SecretStr, request: dict) -> dict:
    ticket = request.get("ticket")
    if (
        set(request) != {"ticket"}
        or not isinstance(ticket, dict)
        or set(ticket) != {"operation", "expires", "proof"}
    ):
        raise GatewayError(403, "module_dispatch_required")
    operation, expires, proof = ticket["operation"], ticket["expires"], ticket["proof"]
    now = int(time.time())
    if (
        not isinstance(operation, str)
        or not re.fullmatch("[0-9a-f]{32}", operation)
        or type(expires) is not int
        or not now < expires <= now + 60
        or not isinstance(proof, str)
        or not re.fullmatch("[0-9a-f]{64}", proof)
    ):
        raise GatewayError(403, "module_dispatch_required")
    message = (
        f"ear-module-task-claim-v2\n{caller.subject}\n{caller.module_id}\n{operation}\n{expires}"
    ).encode("ascii")
    expected = hmac.digest(signer.get_secret_value().encode("ascii"), message, "sha256").hex()
    if not hmac.compare_digest(expected, proof):
        raise GatewayError(403, "module_dispatch_required")
    return {"operation": operation, "expires": expires}


def _digest(token: SecretStr) -> bytes:
    return hashlib.sha256(token.get_secret_value().encode("ascii")).digest()


class ModuleTaskSettings(BaseModel):
    """Bind each credential to a trusted module and account, never to a request."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    managed_module_callers: tuple[ManagedModuleCaller, ...] = Field(
        default=(), max_length=128, repr=False
    )
    interaction_callers: tuple[InteractionCaller, ...] = Field(default=(), repr=False)

    @property
    def has_managed_callers(self) -> bool:
        return bool(self.managed_module_callers)

    @property
    def has_preview_callers(self) -> bool:
        return bool(self.interaction_callers)

    def validate_callers(
        self,
        grants: tuple[str, ...],
        credentials: set[str],
        subjects: set[str],
        ordinary_subjects: set[str],
        *,
        dynamic: bool,
    ) -> None:
        keys: set[tuple[str, str, bool]] = set()
        for binding in self.managed_module_callers:
            key = binding.subject, binding.module_id, binding.permit_only
            credential = binding.token.get_secret_value()
            if (
                binding.module_id not in grants
                or credential in credentials
                or key in keys
                or (binding.subject not in ordinary_subjects and not dynamic)
            ):
                raise ValueError("invalid managed module caller binding")
            keys.add(key)
            credentials.add(credential)
        if any((subject, module, not permit) not in keys for subject, module, permit in keys):
            raise ValueError("managed caller requires distinct scheduler and execution credentials")
        for binding in self.interaction_callers:
            if binding.subject not in subjects:
                raise ValueError("caller requires a configured account subject")
            credential = binding.token.get_secret_value()
            if credential in credentials:
                raise ValueError("aliased multiuser credentials")
            credentials.add(credential)

    def require_preview_layout(self, paths: InteractionPaths | None) -> None:
        if paths is None and self.has_preview_callers:
            raise ValueError("callers require interaction catalog and roots")

    def validate_preview(self, catalog: InstalledCatalog, paths: InteractionPaths) -> None:
        for caller in self.interaction_callers:
            installed = catalog.get(caller.module_id)
            if installed is None or not installed.external:
                raise ValueError("caller requires a catalog interaction module with jobs")
            interaction = installed.manifest.interaction
            if interaction is None or interaction.job_fields is None:
                raise ValueError("caller requires a catalog interaction module with jobs")
            try:
                # Verify owner provisioning and SDK format without initializing or claiming.
                _store(paths, caller).settings()
            except (GatewayError, InteractionUnavailable):
                raise ValueError("caller requires a provisioned interaction store") from None

    def settings_readers(self, subject: str) -> frozenset[str]:
        return frozenset(
            caller.module_id
            for caller in self.managed_module_callers
            if not caller.permit_only and caller.subject == subject
        )

    def module_digests(self) -> list[bytes]:
        return [_digest(caller.token) for caller in self.managed_module_callers]


class ModuleRuntime(Protocol):
    def module_ready(self, subject: str, credential: SecretStr, signer: SecretStr) -> bool: ...
    def policy_subject(self, logical: str) -> str: ...


@dataclass(frozen=True, slots=True, repr=False)
class ModuleTasks:
    controls_root: Path | None
    catalog: InstalledCatalog | None
    grants: tuple[str, ...]
    materials_root: Path | None
    prebound: frozenset[str]
    directory: AccountDirectory | None
    runtime: ModuleRuntime | None
    registry: DynamicAccounts | None

    @contextmanager
    def _admission(
        self, caller: ManagedModuleCaller, signer: SecretStr
    ) -> Iterator[AccountModuleControls]:
        assert self.controls_root is not None and self.catalog is not None
        subject = caller.subject
        prebound = subject in self.prebound
        # Lock order: cache -> directory, never the reverse. Resolve the immutable
        # policy mapping before lifecycle admission. Task keys remain logical.
        policy_subject = subject
        if self.runtime is not None:
            if not prebound:
                if not self.runtime.module_ready(subject, caller.token, signer):
                    raise GatewayError(503, UNAVAILABLE)
                policy_subject = self.runtime.policy_subject(subject)
            else:
                assert self.registry is not None
                self.registry.view()
                if self.registry.denied(caller.token) or self.registry.denied(signer):
                    raise GatewayError(401, "unauthenticated")
        controls = AccountModuleControls(
            self.controls_root, policy_subject, self.catalog, managed_grants=self.grants
        )
        lifecycle = (
            self.directory.module_admission(subject, caller.token, signer, prebound=prebound)
            if self.directory is not None
            else nullcontext(True)
        )
        with lifecycle as active:
            if not active:
                raise GatewayError(403, "module_caller_inactive")
            yield controls

    def execute(
        self,
        caller: ManagedModuleCaller,
        signer: SecretStr,
        action: str,
        raw: bytes,
        *,
        limit: int,
    ) -> tuple[int, dict]:
        """Hold lifecycle admission over the operation and policy over any new claim."""
        subject, module_id = caller.subject, caller.module_id
        with self._admission(caller, signer) as controls:
            if action == "permit":
                return 200, {
                    "subject": subject,
                    "module_id": module_id,
                    "enabled": controls.snapshot().enabled(module_id),
                }
            if caller.permit_only:
                raise GatewayError(403, "module_caller_not_permitted")
            if action == "settings":
                with controls.admission() as policy:
                    if not policy.enabled(module_id):
                        raise GatewayError(403, "module_caller_not_permitted")
                    return 200, controls.task_parameters(module_id, policy)
            assert self.catalog is not None
            item = self.catalog.get(module_id)
            if (
                action not in {"claim", "complete"}
                or item is None
                or item.manifest.metadata.category != "preprocessing"
            ):
                raise GatewayError(403, "module_caller_not_permitted")
            if self.materials_root is None:
                raise GatewayError(404, "not_found")
            from ear_module_sdk.module_contract import Preprocessing

            from ear_api.managed_material_http import task_operation

            body = load_json_object(raw, max_bytes=limit, authority=False)
            if action == "complete":
                # An exact late ACK may settle in-flight work after a module is
                # paused, never after account/credential revocation. No new claim.
                return task_operation(self.materials_root, subject, module_id, action, body)
            with controls.admission() as policy:
                if not policy.enabled(module_id):
                    raise GatewayError(403, "module_caller_not_permitted")
                claim = _claim_ticket(caller, signer, body)
                parameters = controls.task_parameters(module_id, policy)
                contract = item.manifest.contract
                status, data = task_operation(
                    self.materials_root,
                    subject,
                    module_id,
                    action,
                    claim,
                    contract=contract if isinstance(contract, Preprocessing) else None,
                )
                if status == 200 and isinstance(data.get("job"), dict):
                    data["job"]["settings"] = parameters
                return status, data


class _Completion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    request_id: str = Field(min_length=36, max_length=36, repr=False)
    claim_id: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    result: dict[str, Any] | None = Field(repr=False)


def _store(paths: InteractionPaths, caller: InteractionCaller) -> ModuleInteractions:
    path = paths.module(caller.subject, caller.module_id)
    if path is None:
        raise InteractionUnavailable("store_unavailable")
    return ModuleInteractions(path)


def _check_public_result(result: dict[str, Any] | None, token: str, claim_id: str) -> None:
    # Catch accidental copies of this call's secrets before they become browser data.
    # Modules must still return only user-visible application data.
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


def _preview_endpoint(
    settings: Settings, paths: InteractionPaths, caller: InteractionCaller
) -> ASGIApp:
    """Create an endpoint reached only by the matching caller bearer in preview dispatch."""

    async def handle(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if path not in _PREVIEW:
            raise GatewayError(404, "not_found")
        if scope["method"] != "POST":
            error = failure(405, "method_not_allowed")
            error.headers["Allow"] = "POST"
            await error(scope, receive, send)
            return
        if scope.get("raw_path", path.encode()) != path.encode() or scope["query_string"]:
            raise GatewayError(422, "invalid_input")
        if Headers(scope=scope).get("content-type", "").split(";", 1)[0] != "application/json":
            raise GatewayError(415, "json_required")
        envelope = decode_json_object(scope["ear_api.body"].decode("utf-8"))

        def operate() -> dict[str, Any] | None:
            try:
                if path == _CLAIM:
                    if envelope:
                        raise ValueError("empty object required")
                    return _store(paths, caller).claim_remote()
                data = _Completion.model_validate(envelope)
                _check_public_result(data.result, caller.token.get_secret_value(), data.claim_id)
                return _store(paths, caller).complete_remote(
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


def _managed_endpoint(
    neutral: Settings, tasks: ModuleTasks, binding: ManagedModuleCaller, signer: SecretStr
) -> ASGIApp:
    async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        action = scope["path"].rsplit("/", 1)[1]
        if (
            scope.get("raw_path", scope["path"].encode()) != scope["path"].encode()
            or scope["query_string"]
        ):
            raise GatewayError(422, "invalid_input")
        raw = scope["ear_api.body"]
        if (action in {"permit", "settings"} and (scope["method"] != "GET" or raw)) or (
            action not in {"permit", "settings"}
            and (
                scope["method"] != "POST"
                or [v for k, v in scope["headers"] if k == b"content-type"] != [b"application/json"]
            )
        ):
            raise GatewayError(422, "invalid_input")
        status, data = await run_in_threadpool(
            tasks.execute, binding, signer, action, raw, limit=neutral.max_body_bytes
        )
        await response(data, status)(scope, receive, send)

    return Boundary(endpoint, neutral)


class ModuleTaskDispatch:
    """Only handle reserved paths, after ingress and header-size checks."""

    def __init__(
        self,
        config: ModuleTaskSettings,
        neutral: Settings,
        tasks: ModuleTasks,
        *,
        production: bool,
        paths: InteractionPaths | None,
        accounts: tuple[Settings, ...],
    ) -> None:
        self._allowed = _PRIVATE if production else _PREVIEW
        self._targets: list[tuple[bytes, ASGIApp]] = []
        if production:
            signers = {
                (caller.subject, caller.module_id): caller.token
                for caller in config.managed_module_callers
                if caller.permit_only
            }
            for binding in config.managed_module_callers:
                signer = signers[binding.subject, binding.module_id]
                endpoint = _managed_endpoint(neutral, tasks, binding, signer)
                self._targets.append((_digest(binding.token), endpoint))
        elif paths is not None:
            by_subject = {account.bindings[0].subject: account for account in accounts}
            for preview in config.interaction_callers:
                endpoint = _preview_endpoint(by_subject[preview.subject], paths, preview)
                self._targets.append((_digest(preview.token), endpoint))

    async def handle(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        bearer: bytes | None,
        headers: list[tuple[bytes, bytes]],
    ) -> bool:
        path = scope["path"]
        if path not in _PRIVATE:
            return False
        if (
            scope.get(VERIFIED_EXTERNAL_ORIGIN) is not None
            or path not in self._allowed
            or not self._targets
        ):
            await failure(404, "not_found")(scope, receive, send)
            return True
        selected = None
        if bearer is not None:
            digest = hashlib.sha256(bearer).digest()
            for expected, endpoint in self._targets:
                if hmac.compare_digest(expected, digest):
                    selected = endpoint
        if selected is None:
            await failure(401, "unauthenticated")(scope, receive, send)
            return True
        # Never forward the credential into either downstream transport.
        clean = [(k, v) for k, v in headers if k != b"authorization"]
        await selected({**scope, "headers": clean}, receive, send)
        return True
