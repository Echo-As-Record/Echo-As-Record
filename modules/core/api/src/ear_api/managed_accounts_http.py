"""Opt-in directory identity, lifecycle and initialization HTTP; no provisioning."""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from ear_api.account_directory import (
    AccountDirectory,
    AccountRecord,
    AccountRole,
    IssuedAccount,
    Subject,
)
from ear_api.account_module_controls import MODULE_CONTROLS, AccountModuleControls, ModulePreference
from ear_api.boundary import Boundary, response
from ear_api.config import Settings
from ear_api.models import MAX_REVISION
from ear_api.site_model_policy import POLICY_BODY_BYTES, SITE_MODEL_POLICY, LiveModelPolicy
from ear_api.upstream import GatewayError

ME = "/v1/me"
ACCOUNTS = "/v1/settings/accounts"
ACCOUNT_RUNTIME = "/v1/settings/account-runtime"
_RUNTIME_MAX_BODY_BYTES = 1024
_ACCOUNT_EDIT = re.compile(rf"{ACCOUNTS}/([^/]+)/(role|disable|reenable|remove|purge)")
_PUBLIC_FIELDS = {"subject", "role", "state", "revision", "purge_state"}


class _CreateAccountInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    subject: Subject
    role: AccountRole = "user"


class _Revision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    expected_revision: int = Field(ge=1, le=MAX_REVISION)


class _Role(_Revision):
    role: AccountRole


class _Purge(_Revision):
    confirm_subject: Subject


class ManagedAccountsHTTP:
    def __init__(
        self,
        file: Path,
        settings: Settings,
        internal_digests: tuple[bytes, ...],
        *,
        prebound_personal_subjects: frozenset[str],
        runtime_enabled: bool = False,
    ) -> None:
        self.system_controls: AccountModuleControls | None = None
        self.site_model_policy: LiveModelPolicy | None = None
        self.directory = AccountDirectory(file)
        self._purge_requested = os.environ.get("EAR_API_ACCOUNT_PURGE") == "1"
        self._lifecycle_profile = os.environ.get("EAR_API_LIFECYCLE_PROFILE")
        self.settings = settings
        self._runtime_enabled = runtime_enabled
        self._runtime_settings = settings.model_copy(
            update={"max_body_bytes": min(settings.max_body_bytes, _RUNTIME_MAX_BODY_BYTES)}
        )
        self._internal_digests = internal_digests
        # A trusted host must verify ownership before issuing for an existing lane.
        self._prebound_personal_subjects = prebound_personal_subjects

    @property
    def purge_enabled(self) -> bool:
        if not self._purge_requested or self._lifecycle_profile is None:
            return self._purge_requested
        from ear_api import device_never

        return (
            self._lifecycle_profile in (device_never.PROFILE, device_never.MANAGED)
            and self._lifecycle_profile == os.environ.get(device_never.ENV)
            and device_never.enabled()
        )

    def _internal(self, credential: SecretStr) -> bool:
        digest = hashlib.sha256(credential.get_secret_value().encode("ascii")).digest()
        return any(hmac.compare_digest(digest, expected) for expected in self._internal_digests)

    async def authenticate(self, bearer: SecretStr) -> AccountRecord:
        # Internal credentials are never admitted, even if mis-aliased in the directory.
        if self._internal(bearer):
            raise GatewayError(401, "unauthenticated")
        return await run_in_threadpool(self.directory.authenticate, bearer)

    def handles_system(self, method: str, alias: str) -> bool:
        if alias == SITE_MODEL_POLICY:
            return method in {"GET", "PUT"} and self.site_model_policy is not None
        if alias == "/v1/settings/model":
            return method == "GET" and self.system_controls is not None
        return self.system_controls is not None and (
            alias == MODULE_CONTROLS or alias.startswith(MODULE_CONTROLS + "/")
        )

    def _system(self, request: Request, alias: str) -> dict:
        from ear_api.app import body

        if alias == SITE_MODEL_POLICY:
            assert self.site_model_policy is not None
            return self.site_model_policy.handle(request)
        if alias == "/v1/settings/model":
            # Managed-only runtimes use account-scoped gateway profiles. No shared
            # model is selected or synthesized, including on first read.
            assert request.method == "GET"
            return {"mode": "account"}
        controls = self.system_controls
        assert controls is not None
        if alias == MODULE_CONTROLS:
            return {"scope": "global", "modules": controls.global_rows()}
        module = alias.removeprefix(MODULE_CONTROLS + "/")
        policy = (
            controls.snapshot(operator=True)
            if request.method == "GET"
            else controls.update(
                module, ModulePreference.model_validate(body(request)), operator=True
            )
        )
        return {"scope": "global", **controls.row(module, policy, detail=True)}

    def handles(self, method: str, path: str) -> bool:
        if path == ACCOUNT_RUNTIME:
            return self._runtime_enabled and method in {"GET", "POST"}
        if method == "GET" and path in {ME, ACCOUNTS}:
            return True
        if method == "POST" and path == ACCOUNTS:
            return True
        edit = _ACCOUNT_EDIT.fullmatch(path)
        return (
            edit is not None
            and (edit[2] != "purge" or self.purge_enabled)
            and method == ("PUT" if edit[2] == "role" else "POST")
        )

    async def handle(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        identity: AccountRecord,
        bearer: SecretStr,
        system_alias: str | None = None,
    ) -> None:
        async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
            path, method = scope["path"], scope["method"]
            if not self.handles(method, path) and not (
                system_alias and self.handles_system(method, system_alias)
            ):
                raise GatewayError(404, "not_found")
            if scope["query_string"] or (method == "GET" and scope["ear_api.body"]):
                raise GatewayError(422, "invalid_input")
            if system_alias is not None:
                # Recheck the current directory role and private credential deny-set
                # after Boundary has received and validated the complete request.
                if (await self.authenticate(bearer)).role != "admin":
                    raise GatewayError(403, "admin_required")
                result = response(
                    await run_in_threadpool(self._system, Request(scope), system_alias)
                )
            elif path == ME:
                # An active identity is not proof of an assigned lane or Storage readiness.
                result = response({"subject": identity.subject, "role": identity.role})
            elif path == ACCOUNT_RUNTIME:
                result = await self._runtime(Request(scope), identity, bearer)
            elif method == "GET":
                accounts = await run_in_threadpool(self.directory.list_accounts, bearer)
                result = response(
                    {
                        "accounts": [self._public(account) for account in accounts],
                        **({"purge_enabled": True} if self.purge_enabled else {}),
                    }
                )
            else:
                result = await self._mutate(Request(scope), bearer)
            await result(scope, receive, send)

        settings = self._runtime_settings if scope["path"] == ACCOUNT_RUNTIME else self.settings
        # Only this exact administrator endpoint has digest revisions and a
        # larger bounded envelope. Its closed schema replaces integer preflight.
        policy_put = system_alias == SITE_MODEL_POLICY and scope["method"] == "PUT"
        if policy_put:
            settings = settings.model_copy(update={"max_body_bytes": POLICY_BODY_BYTES})
        await Boundary(endpoint, settings, preflight_json=not policy_put)(scope, receive, send)

    def start_initialization(self, bearer: SecretStr) -> str:
        """Legacy cold path. A slot-capable override may raise 503 without enqueuing."""
        return self.directory.request_initialization(bearer)

    async def _runtime(
        self, request: Request, identity: AccountRecord, bearer: SecretStr
    ) -> JSONResponse:
        from ear_api.app import body

        post = request.method == "POST"
        if post and body(request, authority=False):
            raise GatewayError(422, "invalid_input")
        # Multiuser admits the bearer and enforces Origin. Recheck credentials
        # at the directory operation rather than authorizing from that snapshot.
        if identity.subject in self._prebound_personal_subjects:
            if (await self.authenticate(bearer)).subject != identity.subject:
                raise GatewayError(401, "unauthenticated")
            # Static routing is not an initialization proof. Never enqueue a
            # prebound household into the fresh provisioner, including on POST.
            state = await run_in_threadpool(self.directory.initialization, bearer)
        else:
            if self._internal(bearer):
                raise GatewayError(401, "unauthenticated")
            get_state = self.start_initialization if post else self.directory.initialization
            state = await run_in_threadpool(get_state, bearer)
        return response({"state": state}, 202 if post and state == "pending" else 200)

    def _public(self, account: AccountRecord) -> dict:
        row = account.model_dump(include=_PUBLIC_FIELDS)
        if account.subject in self._prebound_personal_subjects and self.purge_enabled:
            row["purge_protected"] = True
        return row

    def _issued(self, issue: IssuedAccount, status: int) -> JSONResponse:
        if self._internal(issue.credential):
            # Do not deliver an internal token even in the event of a generator collision.
            raise GatewayError(503, "account_directory_unavailable")
        return response(
            {
                "account": self._public(issue.account),
                "credential": issue.credential.get_secret_value(),
            },
            status,
        )

    async def _mutate(self, request: Request, bearer: SecretStr) -> JSONResponse:
        from ear_api.app import body

        # `role` is an administrative target field, not requester authority.
        # Each closed envelope is validated independently of Boundary's JSON limits.
        data = body(request, authority=False)
        if request.scope["path"] == ACCOUNTS:
            create = _CreateAccountInput.model_validate(data)
            if create.subject in self._prebound_personal_subjects:
                raise GatewayError(409, "account_subject_reserved")
            return self._issued(
                await run_in_threadpool(
                    self.directory.create, bearer, subject=create.subject, role=create.role
                ),
                201,
            )
        edit = _ACCOUNT_EDIT.fullmatch(request.scope["path"])
        assert edit is not None  # Selected by handles().
        subject, action = edit.groups()
        # Do not authorize a write with the admission snapshot. Pass the bearer
        # so the directory checks current role and target revision under its lock.
        if action == "purge":
            if (
                request.scope.get("raw_path", request.url.path.encode())
                != request.url.path.encode()
            ):
                raise GatewayError(404, "not_found")
            purge = _Purge.model_validate(data)
            if subject in self._prebound_personal_subjects:
                # The managed host does not own the lifecycle of static installations.
                raise GatewayError(409, "account_purge_requires_host")
            record = await run_in_threadpool(
                self.directory.request_purge,
                bearer,
                subject=subject,
                expected_revision=purge.expected_revision,
                confirm_subject=purge.confirm_subject,
            )
            return response(self._public(record), 202 if record.purge_state == "pending" else 200)
        if action == "role":
            role = _Role.model_validate(data)
            record = await run_in_threadpool(
                self.directory.set_role,
                bearer,
                subject=subject,
                role=role.role,
                expected_revision=role.expected_revision,
            )
        else:
            revision = _Revision.model_validate(data).expected_revision
            if action == "reenable":
                if subject in self._prebound_personal_subjects:
                    raise GatewayError(409, "account_recovery_required")
                return self._issued(
                    await run_in_threadpool(
                        self.directory.reenable_with_new_credential,
                        bearer,
                        subject=subject,
                        expected_revision=revision,
                        uninitialized_only=True,
                    ),
                    200,
                )
            change = self.directory.disable if action == "disable" else self.directory.remove
            record = await run_in_threadpool(
                change, bearer, subject=subject, expected_revision=revision
            )
        return response(self._public(record))
