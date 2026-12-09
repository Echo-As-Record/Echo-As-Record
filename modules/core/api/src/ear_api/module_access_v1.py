"""Private SDK v1 compatibility ONLY: legacy credentials, ticket proof and HTTP ABI.

Do not infer any installed module's process model from these optional bindings.
The private route set is closed, including when no eligible caller is configured.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from ear_api.boundary import VERIFIED_EXTERNAL_ORIGIN, Boundary, failure, response
from ear_api.config import Settings
from ear_api.interaction_paths import InteractionPaths
from ear_api.module_manifests import InstalledCatalog
from ear_api.module_tasks import InactiveAccount, ModuleCaller, ModuleTasks, OperationDenied
from ear_api.module_worker import (
    WORKER_PATHS,
    InteractionWorker,
    validate_worker_provisioning,
    worker_endpoint,
)
from ear_api.upstream import GatewayError

_PRIVATE = WORKER_PATHS | {"/v1/module-worker/permit", "/v1/module-worker/settings"}


class ManagedModuleWorker(InteractionWorker):
    permit_only: bool = Field(strict=True)


def _claim_ticket(worker: ManagedModuleWorker, signer: SecretStr, request: dict) -> dict:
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
        f"ear-module-claim-v1\n{worker.subject}\n{worker.module_id}\n{operation}\n{expires}".encode(
            "ascii"
        )
    )
    expected = hmac.digest(signer.get_secret_value().encode("ascii"), message, "sha256").hex()
    if not hmac.compare_digest(expected, proof):
        raise GatewayError(403, "module_dispatch_required")
    return {"operation": operation, "expires": expires}


def _digest(token: SecretStr) -> bytes:
    return hashlib.sha256(token.get_secret_value().encode("ascii")).digest()


def legacy_export(name: str) -> Any:
    """The multiuser import location predates this isolated v1 boundary."""
    exports = {
        "ManagedModuleWorker": ManagedModuleWorker,
        "InteractionWorker": InteractionWorker,
        "WORKER_PATHS": WORKER_PATHS,
        "validate_worker_provisioning": validate_worker_provisioning,
        "worker_endpoint": worker_endpoint,
        "_claim_ticket": _claim_ticket,
    }
    if name not in exports:
        raise AttributeError(name)
    return exports[name]


class PrivateModuleSettings(BaseModel):
    """Preserve the exact deployment keys and Python attributes of the v1 SDK."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    managed_module_workers: tuple[ManagedModuleWorker, ...] = Field(default=(), max_length=128)
    interaction_workers: tuple[InteractionWorker, ...] = Field(default=(), repr=False)

    @property
    def has_managed_callers(self) -> bool:
        return bool(self.managed_module_workers)

    @property
    def has_preview_callers(self) -> bool:
        return bool(self.interaction_workers)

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
        for binding in self.managed_module_workers:
            key = binding.subject, binding.module_id, binding.permit_only
            credential = binding.token.get_secret_value()
            if (
                binding.module_id not in grants
                or credential in credentials
                or key in keys
                or (binding.subject not in ordinary_subjects and not dynamic)
            ):
                raise ValueError("invalid managed module worker binding")
            keys.add(key)
            credentials.add(credential)
        if any((subject, module, not permit) not in keys for subject, module, permit in keys):
            raise ValueError("managed worker requires distinct scheduler and worker credentials")
        for binding in self.interaction_workers:
            if binding.subject not in subjects:
                raise ValueError("worker requires a configured account subject")
            credential = binding.token.get_secret_value()
            if credential in credentials:
                raise ValueError("aliased multiuser credentials")
            credentials.add(credential)

    def require_preview_layout(self, paths: InteractionPaths | None) -> None:
        if paths is None and self.has_preview_callers:
            raise ValueError("workers require interaction catalog and roots")

    def validate_preview(self, catalog: InstalledCatalog, paths: InteractionPaths) -> None:
        validate_worker_provisioning(catalog, paths, self.interaction_workers)

    def settings_readers(self, subject: str) -> frozenset[str]:
        return frozenset(
            w.module_id
            for w in self.managed_module_workers
            if not w.permit_only and w.subject == subject
        )

    settings_workers = settings_readers

    def module_digests(self) -> list[bytes]:
        return [_digest(w.token) for w in self.managed_module_workers]


def _managed_endpoint(
    neutral: Settings, tasks: ModuleTasks, binding: ManagedModuleWorker, signer: SecretStr
) -> ASGIApp:
    caller = ModuleCaller(
        binding.subject, binding.module_id, binding.token, signer, not binding.permit_only
    )

    def operation(action: str, raw: bytes) -> tuple[int, dict]:
        try:
            return tasks.execute(
                caller,
                action,
                raw,
                limit=neutral.max_body_bytes,
                verify_ticket=lambda request: _claim_ticket(binding, signer, request),
            )
        except InactiveAccount:
            raise GatewayError(403, "module_worker_inactive") from None
        except OperationDenied:
            raise GatewayError(403, "module_worker_not_permitted") from None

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
        status, data = await run_in_threadpool(operation, action, raw)
        await response(data, status)(scope, receive, send)

    return Boundary(endpoint, neutral)


class PrivateModuleDispatch:
    """Only handle reserved paths, after ingress and header-size checks."""

    def __init__(
        self,
        config: PrivateModuleSettings,
        neutral: Settings,
        tasks: ModuleTasks,
        *,
        production: bool,
        paths: InteractionPaths | None,
        accounts: tuple[Settings, ...],
    ) -> None:
        self._allowed = _PRIVATE if production else WORKER_PATHS
        self._targets: list[tuple[bytes, ASGIApp]] = []
        if production:
            signers = {
                (w.subject, w.module_id): w.token
                for w in config.managed_module_workers
                if w.permit_only
            }
            for binding in config.managed_module_workers:
                signer = signers[binding.subject, binding.module_id]
                endpoint = _managed_endpoint(neutral, tasks, binding, signer)
                self._targets.append((_digest(binding.token), endpoint))
        elif paths is not None:
            by_subject = {account.bindings[0].subject: account for account in accounts}
            for preview in config.interaction_workers:
                endpoint = worker_endpoint(by_subject[preview.subject], paths, preview)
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
