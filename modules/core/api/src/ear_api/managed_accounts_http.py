"""Opt-in directory identity and account lifecycle HTTP, with no lane provisioning."""

from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.types import Receive, Scope, Send

from ear_api.account_directory import (
    AccountDirectory,
    AccountRecord,
    AccountRole,
    IssuedAccount,
    Subject,
)
from ear_api.app import body
from ear_api.boundary import Boundary, response
from ear_api.config import Settings
from ear_api.models import MAX_REVISION
from ear_api.upstream import GatewayError

ME = "/v1/me"
ACCOUNTS = "/v1/settings/accounts"
_ACCOUNT_EDIT = re.compile(rf"{ACCOUNTS}/([^/]+)/(role|disable|reenable|remove)")
_PUBLIC_FIELDS = {"subject", "role", "state", "revision"}


class _CreateAccountInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    subject: Subject
    role: AccountRole = "user"


class _Revision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    expected_revision: int = Field(ge=1, le=MAX_REVISION)


class _Role(_Revision):
    role: AccountRole


class ManagedAccountsHTTP:
    def __init__(
        self,
        file: Path,
        settings: Settings,
        internal_digests: tuple[bytes, ...],
        *,
        prebound_personal_subjects: frozenset[str],
    ) -> None:
        self.directory = AccountDirectory(file)
        self.settings = settings
        self._internal_digests = internal_digests
        # A trusted host must verify ownership before issuing for an existing lane.
        self._prebound_personal_subjects = prebound_personal_subjects

    def _internal(self, credential: SecretStr) -> bool:
        digest = hashlib.sha256(credential.get_secret_value().encode("ascii")).digest()
        return any(hmac.compare_digest(digest, expected) for expected in self._internal_digests)

    async def authenticate(self, bearer: SecretStr) -> AccountRecord:
        # Internal credentials are never admitted, even if mis-aliased in the directory.
        if self._internal(bearer):
            raise GatewayError(401, "unauthenticated")
        return await run_in_threadpool(self.directory.authenticate, bearer)

    @staticmethod
    def handles(method: str, path: str) -> bool:
        if method == "GET" and path in {ME, ACCOUNTS}:
            return True
        if method == "POST" and path == ACCOUNTS:
            return True
        edit = _ACCOUNT_EDIT.fullmatch(path)
        return edit is not None and method == ("PUT" if edit[2] == "role" else "POST")

    async def handle(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        identity: AccountRecord,
        bearer: SecretStr,
    ) -> None:
        async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
            path, method = scope["path"], scope["method"]
            if scope["query_string"] or (method == "GET" and scope["ear_api.body"]):
                raise GatewayError(422, "invalid_input")
            if path == ME:
                # An active identity is not proof of an assigned lane or Storage readiness.
                result = response({"subject": identity.subject, "role": identity.role})
            elif method == "GET":
                accounts = await run_in_threadpool(self.directory.list_accounts, bearer)
                result = response(
                    {
                        "accounts": [
                            account.model_dump(include=_PUBLIC_FIELDS) for account in accounts
                        ]
                    }
                )
            else:
                result = await self._mutate(Request(scope), bearer)
            await result(scope, receive, send)

        await Boundary(endpoint, self.settings)(scope, receive, send)

    def _issued(self, issue: IssuedAccount, status: int) -> JSONResponse:
        if self._internal(issue.credential):
            # Do not deliver an internal token even in the event of a generator collision.
            raise GatewayError(503, "account_directory_unavailable")
        return response(
            {
                "account": issue.account.model_dump(include=_PUBLIC_FIELDS),
                "credential": issue.credential.get_secret_value(),
            },
            status,
        )

    async def _mutate(self, request: Request, bearer: SecretStr) -> JSONResponse:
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
                    ),
                    200,
                )
            change = self.directory.disable if action == "disable" else self.directory.remove
            record = await run_in_threadpool(
                change, bearer, subject=subject, expected_revision=revision
            )
        return response(record.model_dump(include=_PUBLIC_FIELDS))
