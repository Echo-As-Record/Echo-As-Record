"""Local one-login identities and initialization state; no resource provisioning."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from ear_api.models import MAX_REVISION, decode_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

_UNAVAILABLE = "account_directory_unavailable"
_LIMIT = 1 << 20
_MAX_ACCOUNTS = 256  # Includes tombstones: never recycle a subject.
# Leave room below the file limit for lifecycle edits even when issuance is full.
_MAX_ISSUES = 12_000
_MARKER = b"ear-account-directory-v1\n"
_BEARER = re.compile(r"[A-Za-z0-9_-]{43}")

# Canonical, case-sensitive identifiers. The length bound also excludes bearers.
Subject = Annotated[str, Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")]
AccountRole = Literal["user", "admin"]
AccountState = Literal["active", "disabled", "removed"]
_Initialization = Literal["uninitialized", "pending", "ready", "blocked"]
_Revision = Annotated[int, Field(ge=1, le=MAX_REVISION)]
_Digest = Annotated[str, Field(pattern=r"\A[0-9a-f]{64}\z")]
Bearer = str | SecretStr | None


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class _SubjectInput(_Strict):
    subject: Subject


class _CreateInput(_SubjectInput):
    role: AccountRole


class _Edit(_SubjectInput):
    expected_revision: _Revision


class _RoleEdit(_Edit):
    role: AccountRole


class AccountRecord(_SubjectInput):
    """Credential-free snapshot. Never use it to authorize a later write."""

    role: AccountRole
    state: AccountState
    revision: _Revision


@dataclass(frozen=True, slots=True)
class IssuedAccount:
    """Deliver once via a trusted channel; only explicit unwrapping reveals the secret."""

    account: AccountRecord
    credential: SecretStr = field(repr=False, compare=False)


class _Entry(AccountRecord):
    # Only the last issue of an active account authenticates. Keep retired hashes
    # even in tombstones so a generator collision cannot restore an old credential.
    issued: list[_Digest] = Field(min_length=1, repr=False)
    initialization: _Initialization = "uninitialized"  # Also the default for legacy entries.

    def public(self) -> AccountRecord:
        return AccountRecord(
            subject=self.subject, role=self.role, state=self.state, revision=self.revision
        )


class _State(_Strict):
    version: int = Field(ge=1, le=1)
    accounts: list[_Entry] = Field(min_length=1, max_length=_MAX_ACCOUNTS)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        issued = [digest for account in self.accounts for digest in account.issued]
        if (
            len({account.subject for account in self.accounts}) != len(self.accounts)
            or len(issued) > _MAX_ISSUES
            or len(set(issued)) != len(issued)
            or not any(_active_admin(account) for account in self.accounts)
        ):
            raise ValueError("inconsistent account directory")
        return self


def _active_admin(account: AccountRecord) -> bool:
    return account.state == "active" and account.role == "admin"


def _input[T: _SubjectInput](model: type[T], **values: object) -> T:
    try:
        return model.model_validate(values)
    except ValueError:
        pass  # Do not propagate validation input, even as an exception context.
    raise GatewayError(422, "invalid_input")


def _digest(bearer: Bearer) -> str:
    value = bearer.get_secret_value() if isinstance(bearer, SecretStr) else bearer
    if type(value) is not str or not _BEARER.fullmatch(value):
        raise GatewayError(401, "unauthenticated")
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class AccountDirectory:
    """An owner-private JSON file under a stable, trusted, 0700 host directory.

    Bootstrap is a host-only call, never a request handler or startup fallback.
    The sibling initialization marker independently guards against loss of the
    data file. Keep both files in place; deleting/replacing the entire store or
    restoring an older snapshot is outside the trusted-host contract. After an
    I/O error, reread before retrying; an atomic replace may already have landed.
    """

    def __init__(self, path: Path) -> None:
        self._file = PrivateSettingsFile(path, _LIMIT, _UNAVAILABLE, trusted_parents=True)
        self._marker = PrivateSettingsFile(
            path.parent / (path.name + ".initialized"),
            len(_MARKER),
            _UNAVAILABLE,
            trusted_parents=True,
        )

    def _read(self, directory: int) -> _State:
        if self._marker.read(directory) != _MARKER:
            raise GatewayError(503, _UNAVAILABLE)
        raw = self._file.read(directory)
        if raw is not None:
            try:
                return _State.model_validate(decode_json_object(raw, max_bytes=_LIMIT))
            except ValueError:
                pass
        raise GatewayError(503, _UNAVAILABLE)

    def _write(self, directory: int, accounts: list[_Entry]) -> None:
        state = _State(version=1, accounts=accounts)
        data = (state.model_dump_json() + "\n").encode("ascii")
        if len(data) > _LIMIT:
            raise GatewayError(409, "account_directory_capacity")
        self._file.write(directory, data)

    @staticmethod
    def _issue(accounts: list[_Entry]) -> tuple[SecretStr, str]:
        issued = {digest for account in accounts for digest in account.issued}
        if len(issued) >= _MAX_ISSUES:
            raise GatewayError(409, "account_directory_capacity")
        for _ in range(4):
            credential = SecretStr(secrets.token_urlsafe(32))
            digest = _digest(credential)
            if digest not in issued:
                return credential, digest
        raise GatewayError(503, _UNAVAILABLE)

    def bootstrap(self, *, subject: str) -> IssuedAccount:
        """Initialize a fresh host path once, issuing its initial admin credential."""
        request = _input(_SubjectInput, subject=subject)
        with self._file.locked(write=True) as directory:
            marker = self._marker.read(directory)
            if marker is not None and marker != _MARKER:
                raise GatewayError(503, _UNAVAILABLE)
            if marker is not None or self._file.read(directory) is not None:
                raise GatewayError(409, "account_directory_already_initialized")
            credential, digest = self._issue([])
            entry = _Entry(
                subject=request.subject, role="admin", state="active", revision=1, issued=[digest]
            )
            # Record the one-time claim first. A failure after the claim leaves
            # the store closed, even if the data file never became visible.
            self._marker.write(directory, _MARKER)
            self._write(directory, [entry])
            return IssuedAccount(entry.public(), credential)

    @contextmanager
    def _authorized(
        self, bearer: Bearer, *, admin: bool = False, write: bool = False
    ) -> Iterator[tuple[int, _State, _Entry]]:
        digest = _digest(bearer)
        with self._file.locked(write=write) as directory:
            state = self._read(directory)
            caller = None
            for account in state.accounts:
                if account.state == "active" and hmac.compare_digest(account.issued[-1], digest):
                    caller = account
            if caller is None:
                raise GatewayError(401, "unauthenticated")
            if admin and caller.role != "admin":
                raise GatewayError(403, "admin_required")
            yield directory, state, caller

    def authenticate(self, bearer: Bearer) -> AccountRecord:
        """Resolve the current subject and role from a raw bearer (no header prefix)."""
        with self._authorized(bearer) as (_, _, caller):
            return caller.public()

    def initialization(self, bearer: Bearer) -> str:
        """Read only the active caller's private initialization state."""
        with self._authorized(bearer) as (_, _, caller):
            return caller.initialization

    def request_initialization(self, bearer: Bearer) -> str:
        """Durably queue the active caller once, without running host work."""
        with self._authorized(bearer, write=True) as (directory, state, caller):
            if caller.initialization != "uninitialized":
                return caller.initialization
            self._set_initialization(directory, state, caller, "pending")
            return "pending"

    @contextmanager
    def personal_admission(
        self, bearer: SecretStr, identity: AccountRecord, *, prebound: bool
    ) -> Iterator[None]:
        """Reauthenticate after the full body arrived; hold only over local queue admission."""
        with self._authorized(bearer) as (_, _, caller):
            if caller.subject != identity.subject or caller.role != identity.role:
                raise GatewayError(401, "unauthenticated")
            if not prebound and caller.initialization != "ready":
                raise GatewayError(503, "personal_lane_unavailable")
            yield

    @contextmanager
    def module_admission(
        self, subject: str, worker: SecretStr, signer: SecretStr, *, prebound: bool
    ) -> Iterator[bool]:
        """Local claim admission only. Reject collisions with *all* issued login credentials."""
        digests = (_digest(worker), _digest(signer))
        with self._file.locked(write=False) as directory:
            state = self._read(directory)
            if any(
                hmac.compare_digest(digest, old)
                for entry in state.accounts
                for old in entry.issued
                for digest in digests
            ):
                raise GatewayError(401, "unauthenticated")
            entry = self._find(state, subject)
            yield entry.state == "active" and (prebound or entry.initialization == "ready")

    def runtime_status(self, subject: str) -> tuple[str, str]:
        """Trusted local snapshot of lifecycle and initialization; missing raises."""
        request = _input(_SubjectInput, subject=subject)
        with self._file.locked(write=False) as directory:
            entry = self._find(self._read(directory), request.subject)
            return entry.state, entry.initialization

    @contextmanager
    def runtime_admission(self, subject: str) -> Iterator[bool]:
        """Hold the shared lifecycle lock for a short trusted admission decision.

        Use only for a local grant or a logical decision before remote work.
        Never hold this across network calls, worker waits, or model execution.
        """
        request = _input(_SubjectInput, subject=subject)
        with self._file.locked(write=False) as directory:
            entry = self._find(self._read(directory), request.subject)
            yield entry.state == "active" and entry.initialization == "ready"

    def pending_initializations(self) -> tuple[str, ...]:
        """Trusted host enumeration; a snapshot, not a claim on any work."""
        with self._file.locked(write=False) as directory:
            return tuple(
                entry.subject
                for entry in self._read(directory).accounts
                if entry.state == "active" and entry.initialization == "pending"
            )

    def finish_initialization(self, subject: str, *, ready: bool) -> bool:
        """Trusted host CAS. Leave retriable work pending; blocked stays blocked."""
        request = _input(_SubjectInput, subject=subject)
        if type(ready) is not bool:
            raise GatewayError(422, "invalid_input")
        with self._file.locked(write=True) as directory:
            state = self._read(directory)
            entry = next(
                (entry for entry in state.accounts if entry.subject == request.subject), None
            )
            if entry is None or entry.state != "active" or entry.initialization != "pending":
                return False
            self._set_initialization(directory, state, entry, "ready" if ready else "blocked")
            return True

    def _set_initialization(
        self,
        directory: int,
        state: _State,
        entry: _Entry,
        initialization: _Initialization,
    ) -> None:
        # This is private host state, independent of the public lifecycle revision.
        updated = entry.model_copy(update={"initialization": initialization})
        self._write(directory, [updated if other is entry else other for other in state.accounts])

    def list_accounts(self, bearer: Bearer) -> tuple[AccountRecord, ...]:
        with self._authorized(bearer, admin=True) as (_, state, _):
            return tuple(entry.public() for entry in state.accounts)

    def read_account(self, bearer: Bearer, *, subject: str) -> AccountRecord:
        with self._authorized(bearer, admin=True) as (_, state, _):
            request = _input(_SubjectInput, subject=subject)
            return self._find(state, request.subject).public()

    def create(self, bearer: Bearer, *, subject: str, role: AccountRole = "user") -> IssuedAccount:
        with self._authorized(bearer, admin=True, write=True) as (directory, state, _):
            request = _input(_CreateInput, subject=subject, role=role)
            if any(entry.subject == request.subject for entry in state.accounts):
                raise GatewayError(409, "account_subject_reserved")
            if len(state.accounts) >= _MAX_ACCOUNTS:
                raise GatewayError(409, "account_directory_capacity")
            credential, digest = self._issue(state.accounts)
            entry = _Entry(
                subject=request.subject,
                role=request.role,
                state="active",
                revision=1,
                issued=[digest],
            )
            self._write(directory, [*state.accounts, entry])
            return IssuedAccount(entry.public(), credential)

    @staticmethod
    def _find(state: _State, subject: str) -> _Entry:
        for entry in state.accounts:
            if entry.subject == subject:
                return entry
        raise GatewayError(404, "account_not_found")

    def _edit_target(self, state: _State, request: _Edit) -> _Entry:
        entry = self._find(state, request.subject)
        if entry.revision != request.expected_revision:
            raise GatewayError(409, "account_revision_conflict")
        if entry.state == "removed":
            raise GatewayError(409, "account_state_conflict")
        return entry

    def _replace(
        self,
        directory: int,
        state: _State,
        entry: _Entry,
        *,
        role: AccountRole,
        new_state: AccountState,
        new_digest: str | None = None,
    ) -> AccountRecord:
        if (
            _active_admin(entry)
            and (role != "admin" or new_state != "active")
            and not any(other is not entry and _active_admin(other) for other in state.accounts)
        ):
            raise GatewayError(409, "last_active_admin")
        if entry.revision == MAX_REVISION:
            raise GatewayError(409, "account_revision_exhausted")
        updated = _Entry(
            subject=entry.subject,
            role=role,
            state=new_state,
            revision=entry.revision + 1,
            issued=entry.issued if new_digest is None else [*entry.issued, new_digest],
            initialization=entry.initialization,
        )
        self._write(directory, [updated if other is entry else other for other in state.accounts])
        return updated.public()

    def set_role(
        self, bearer: Bearer, *, subject: str, role: AccountRole, expected_revision: int
    ) -> AccountRecord:
        with self._authorized(bearer, admin=True, write=True) as (directory, state, _):
            request = _input(
                _RoleEdit, subject=subject, expected_revision=expected_revision, role=role
            )
            entry = self._edit_target(state, request)
            if entry.role == request.role:
                return entry.public()
            return self._replace(directory, state, entry, role=request.role, new_state=entry.state)

    def disable(self, bearer: Bearer, *, subject: str, expected_revision: int) -> AccountRecord:
        with self._authorized(bearer, admin=True, write=True) as (directory, state, _):
            request = _input(_Edit, subject=subject, expected_revision=expected_revision)
            entry = self._edit_target(state, request)
            if entry.state != "active":
                raise GatewayError(409, "account_state_conflict")
            return self._replace(directory, state, entry, role=entry.role, new_state="disabled")

    def reenable_with_new_credential(
        self,
        bearer: Bearer,
        *,
        subject: str,
        expected_revision: int,
        uninitialized_only: bool = False,
    ) -> IssuedAccount:
        with self._authorized(bearer, admin=True, write=True) as (directory, state, _):
            request = _input(_Edit, subject=subject, expected_revision=expected_revision)
            entry = self._edit_target(state, request)
            if entry.state != "disabled":
                raise GatewayError(409, "account_state_conflict")
            if uninitialized_only and entry.initialization != "uninitialized":
                raise GatewayError(409, "account_recovery_required")
            credential, digest = self._issue(state.accounts)
            account = self._replace(
                directory, state, entry, role=entry.role, new_state="active", new_digest=digest
            )
            return IssuedAccount(account, credential)

    def remove(self, bearer: Bearer, *, subject: str, expected_revision: int) -> AccountRecord:
        """Permanently tombstone the subject; this never touches business data."""
        with self._authorized(bearer, admin=True, write=True) as (directory, state, _):
            request = _input(_Edit, subject=subject, expected_revision=expected_revision)
            entry = self._edit_target(state, request)
            return self._replace(directory, state, entry, role=entry.role, new_state="removed")
