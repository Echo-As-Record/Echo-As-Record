"""Store one write-only Bearer credential in the gateway's private runtime format."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr, model_validator

from ear_api.models import MAX_REVISION, decode_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_api.site_model_policy import LiveModelPolicy
from ear_api.upstream import GatewayError

ACCOUNT_MODEL = "/v1/settings/account-model"
ACCOUNT_MODEL_MAX_TEXT = 8194
_LIMIT = 16 * 1024
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,8192}={0,2}")


def approved_base(value: object) -> str:
    # Imported only for the opt-in surface; use the runtime's own URL grammar.
    from ear_llm_gateway.account_profile import validate_model_base_url

    return validate_model_base_url(value)


def _require_true(value: object) -> Literal[True]:
    # Literal[True] alone can also match numbers that compare equal to True.
    if value is not True:
        raise ValueError("expected true")
    return True


_TrueFlag = Annotated[Literal[True], BeforeValidator(_require_true)]


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class _Input(_StrictModel):
    base_url: str = Field(max_length=2048)
    model: str = Field(max_length=128)

    @model_validator(mode="after")
    def valid_destination(self) -> Self:
        from ear_llm_gateway.openai_compatible import valid_model_id

        approved_base(self.base_url)
        if not valid_model_id(self.model):
            raise ValueError("invalid model")
        return self


class AccountModelChange(_Input):
    expected_revision: int = Field(ge=1, le=MAX_REVISION)
    api_key: SecretStr | None = None

    @model_validator(mode="after")
    def valid_key(self) -> Self:
        if "api_key" in self.model_fields_set and (
            self.api_key is None or not _BEARER.fullmatch(self.api_key.get_secret_value())
        ):
            raise ValueError("invalid model credential")
        return self


class AccountModelClear(_StrictModel):
    clear: _TrueFlag
    expected_revision: int = Field(ge=1, le=MAX_REVISION)


def parse_account_model_change(data: dict[str, Any]) -> AccountModelChange | AccountModelClear:
    # Presence selects clear; even false/null cannot fall through to configure.
    if "clear" in data:
        return AccountModelClear.model_validate(data)
    return AccountModelChange.model_validate(data)


class _Profile(_Input):
    api_key: SecretStr
    # The gateway wire format admits up to int64. Browser-managed revisions use
    # the API revision bound; a foreign out-of-range revision cannot be edited.
    revision: int = Field(ge=1, le=MAX_REVISION)

    @model_validator(mode="after")
    def valid_key(self) -> Self:
        token = self.api_key.get_secret_value()
        if not _BEARER.fullmatch(token) or token in self.model:
            raise ValueError("invalid model credential")
        return self


class _Tombstone(_StrictModel):
    # Keep the CAS revision but not the credential or other profile fields.
    # This deliberately cannot satisfy the gateway's exact runnable profile shape.
    cleared: _TrueFlag
    revision: int = Field(ge=2, le=MAX_REVISION)


@dataclass(frozen=True)
class _Destinations:
    approved: tuple[str, ...]
    allow_public_https: bool

    def permitted(self, base: str) -> bool:
        # Shared, offline grammar. Only the gateway may resolve/connect on an actual call.
        from ear_llm_gateway.account_profile import validate_account_model_base_url

        try:
            validate_account_model_base_url(
                base, self.approved, allow_public_https=self.allow_public_https
            )
        except ValueError:
            return False
        return True


class AccountModelSettings:
    def __init__(
        self,
        path: Path,
        approved: tuple[str, ...],
        *,
        allow_public_https: bool = False,
        site_model_policy: LiveModelPolicy | None = None,
    ) -> None:
        self._file = PrivateSettingsFile(
            path, _LIMIT, "account_model_unavailable", trusted_parents=True
        )
        self._static = _Destinations(approved, allow_public_https)
        self._site = site_model_policy

    def _destinations(self, *, configuring: bool = False) -> _Destinations:
        if self._site is None:
            return self._static
        try:
            policy = self._site.read()
        except GatewayError:
            if configuring:
                raise
            # Preserve visibility of the CAS revision and ability to clear even
            # when the site policy is unreadable. Never use the startup grant.
            return _Destinations((), False)
        return _Destinations(policy.approved_base_urls, policy.allow_public_https)

    def _read(self, directory: int) -> _Profile | _Tombstone | None:
        raw = self._file.read(directory)
        if raw is None:
            return None
        try:
            data = decode_json_object(raw, max_bytes=_LIMIT)
            if "cleared" in data:
                return _Tombstone.model_validate(data)
            return _Profile.model_validate(data)
        except ValueError:
            raise GatewayError(503, "account_model_unavailable") from None

    def _write(self, directory: int, state: _Profile | _Tombstone, access: _Destinations) -> dict:
        data = state.model_dump(exclude={"api_key"})
        if isinstance(state, _Profile):
            data["api_key"] = state.api_key.get_secret_value()
        self._file.write(directory, (json.dumps(data, separators=(",", ":")) + "\n").encode())
        return self._public(state, access)

    @staticmethod
    def _public(state: _Profile | _Tombstone | None, access: _Destinations) -> dict:
        visible = (
            state
            if isinstance(state, _Profile)
            and access.permitted(state.base_url)
            and (
                state.base_url in access.approved
                or state.api_key.get_secret_value() not in state.base_url
            )
            else None
        )
        return {
            "revision": state.revision if state is not None else 1,
            "configured": visible is not None,
            "base_url": visible.base_url if visible else None,
            "model": visible.model if visible else None,
            "has_api_key": isinstance(state, _Profile),
            "approved_base_urls": access.approved,
            **({"allow_public_https": True} if access.allow_public_https else {}),
        }

    @staticmethod
    def _next_revision(revision: int) -> int:
        if revision == MAX_REVISION:
            raise GatewayError(409, "account_model_revision_exhausted")
        return revision + 1

    def read(self) -> dict:
        with self._file.locked(write=False) as directory:
            return self._public(self._read(directory), self._destinations())

    def update(self, update: AccountModelChange | AccountModelClear) -> dict:
        with (
            self._file.locked(write=True) as directory,
            self._site.lock if self._site is not None else nullcontext(),
        ):
            access = self._destinations(configuring=isinstance(update, AccountModelChange))
            if isinstance(update, AccountModelChange) and not access.permitted(update.base_url):
                raise GatewayError(422, "account_model_base_not_approved")
            state = self._read(directory)
            revision = state.revision if state is not None else 1
            if revision != update.expected_revision:
                raise GatewayError(409, "account_model_conflict")
            if isinstance(update, AccountModelClear):
                return self._write(
                    directory,
                    _Tombstone(cleared=True, revision=self._next_revision(revision)),
                    access,
                )

            current = state if isinstance(state, _Profile) else None
            key = update.api_key
            if key is None:
                if current is None or current.base_url != update.base_url:
                    raise GatewayError(422, "account_model_key_required")
                key = current.api_key
            # A custom base and model are both returned to the UI. Do not let a
            # pasted credential become a public path component during a key rotation.
            visible = [update.model]
            if update.base_url not in access.approved:
                visible.append(update.base_url)
            if any(
                key.get_secret_value() in value
                or (current is not None and current.api_key.get_secret_value() in value)
                for value in visible
            ):
                raise GatewayError(422, "invalid_input")
            if current is not None and (
                current.model == update.model
                and current.base_url == update.base_url
                and current.api_key == key
            ):
                return self._public(current, access)
            return self._write(
                directory,
                _Profile(
                    base_url=update.base_url,
                    model=update.model,
                    api_key=key,
                    revision=self._next_revision(revision),
                ),
                access,
            )
