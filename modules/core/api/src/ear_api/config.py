"""Explicit deployment bindings; authority is rechecked against storage on every use."""

from __future__ import annotations

import hashlib
import hmac
import re
from pathlib import Path
from typing import Annotated, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

MAX_AUDIO_BYTES = 512 << 20  # HTTP admission ceiling; no decoder import.
Token = Annotated[SecretStr, Field(min_length=43, max_length=43)]
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(strict=True, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    role: Literal["user", "admin"]
    token: Token | None = None
    storage_token: Token

    @model_validator(mode="after")
    def tokens_valid(self) -> Self:
        for value in (self.token, self.storage_token):
            if (
                value is not None
                and re.fullmatch(r"[A-Za-z0-9_-]{43}", value.get_secret_value()) is None
            ):
                raise ValueError("invalid credential configuration")
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", self.subject) is None:
            raise ValueError("invalid subject configuration")
        return self


class RecordingTrialCapacity(BaseModel):
    """Opt-in admission limits for the recording upload trial spool."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    min_free_bytes: int = Field(default=4 << 30, ge=1)
    max_blob_bytes: int = Field(default=256 << 20, ge=1)
    max_blob_entries: int = Field(default=256, ge=1, le=4096)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    storage_url: str = Field(strict=True)
    bindings: tuple[Binding, ...] = Field(min_length=1, max_length=64)
    public_origin: str | None = Field(default=None, strict=True)
    static_dir: Path | None = Path(__file__).with_name("static")
    execution_journal: Path | None = None
    model_settings_file: Path | None = None
    recording_intake_root: Path | None = None
    recording_intake_owner: str | None = Field(default=None, strict=True)
    recording_upload_max_bytes: int = Field(
        default=MAX_AUDIO_BYTES, strict=True, ge=1, le=MAX_AUDIO_BYTES
    )
    recording_upload_timeout: float = Field(
        default=300, strict=True, gt=0, le=1800, allow_inf_nan=False
    )
    recording_upload_trial_capacity: RecordingTrialCapacity | None = None
    location_upload_owner: str | None = Field(default=None, strict=True)
    location_upload_storage_token: Token | None = None
    dialogue_upload_owner: str | None = Field(default=None, strict=True)
    dialogue_upload_storage_token: Token | None = None
    module_settings_file: Path | None = None
    module_center_directory: Path | None = None
    authenticated_module_center: bool = Field(default=False, strict=True)
    external_modules_directory: Path | None = None
    external_modules_runtime_directory: Path | None = None
    execution_action_v2: bool = Field(default=False, strict=True)
    source_evidence_read: bool = Field(default=False, strict=True)
    chat_evidence_read: bool = Field(default=False, strict=True)
    test_no_auth: bool = Field(default=False, strict=True)
    test_no_auth_role: Literal["user", "admin"] = "user"
    test_no_auth_model_settings: bool = Field(default=False, strict=True)
    timeout: float = Field(default=10, strict=True, gt=0, le=60, allow_inf_nan=False)
    max_body_bytes: int = Field(default=65536, strict=True, ge=1024, le=65536)
    body_timeout: float = Field(default=10, strict=True, gt=0, le=30, allow_inf_nan=False)

    @model_validator(mode="after")
    def isolated_bindings(self) -> Self:
        for address in (self.storage_url, self.public_origin):
            if address is None:
                continue
            try:
                if any(char in "?#" or ord(char) <= 32 or ord(char) == 127 for char in address):
                    raise ValueError
                url = httpx.URL(address)
                if (
                    url.scheme not in {"http", "https"}
                    or not url.host
                    or url.userinfo
                    or url.query
                    or url.fragment
                    or url.raw_path != b"/"
                ):
                    raise ValueError
            except (httpx.InvalidURL, ValueError):
                raise ValueError("invalid configured origin") from None
        if len({b.subject for b in self.bindings}) != len(self.bindings):
            raise ValueError("identity bindings must be distinct")
        # Separate credential domains too: an API bearer must never be usable at storage,
        # even through another binding or in the opposite role.
        credentials = [
            secret.get_secret_value()
            for binding in self.bindings
            for secret in (binding.token, binding.storage_token)
            if secret is not None
        ]
        if self.location_upload_storage_token is not None:
            secret = self.location_upload_storage_token.get_secret_value()
            if re.fullmatch(r"[A-Za-z0-9_-]{43}", secret) is None:
                raise ValueError("invalid location intake credential")
            credentials.append(secret)
            if self.public_origin is None or self.location_owner is None:
                raise ValueError("location intake requires explicit origin and ordinary owner")
        elif self.location_upload_owner is not None:
            raise ValueError("location intake owner requires a scoped Storage credential")
        if self.dialogue_upload_storage_token is not None:
            secret = self.dialogue_upload_storage_token.get_secret_value()
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
                raise ValueError("invalid dialogue intake credential")
            credentials.append(secret)
            if (
                self.test_no_auth
                or not self.public_origin
                or not any(
                    b.subject == self.dialogue_upload_owner and b.role == "user"
                    for b in self.bindings
                )
            ):
                raise ValueError("dialogue intake requires an authenticated user and origin")
        elif self.dialogue_upload_owner is not None:
            raise ValueError("dialogue intake requires a scoped Storage credential")
        if len(set(credentials)) != len(credentials):
            raise ValueError("identity bindings must be distinct")
        if not self.test_no_auth and self.test_no_auth_role != "user":
            raise ValueError("test_no_auth_role=admin requires test_no_auth")
        if not self.test_no_auth and any(b.token is None for b in self.bindings):
            raise ValueError("authenticated bindings require an API token")
        if self.test_no_auth_model_settings and (
            not self.test_no_auth
            or self.test_no_auth_role != "admin"
            or self.model_settings_file is None
        ):
            raise ValueError(
                "no-auth model settings require explicit loopback admin and settings file"
            )
        if self.test_no_auth:
            if (
                self.public_origin is None
                or httpx.URL(self.public_origin).host not in LOOPBACK_HOSTS
            ):
                raise ValueError("test_no_auth requires an explicit loopback public_origin")
            roles = ("user", "admin") if self.test_no_auth_role == "admin" else ("user",)
            for role in roles:
                if sum(b.role == role for b in self.bindings) != 1:
                    raise ValueError("test_no_auth requires exactly one binding per selected role")
        if self.recording_intake_root is not None:
            root = self.recording_intake_root
            if not root.is_absolute() or not root.name or ".." in root.parts:
                raise ValueError("recording_intake_root requires an absolute spool path")
            if self.static_dir is not None:
                static = self.static_dir.resolve()
                spool = root.resolve()
                if static.is_relative_to(spool) or spool.is_relative_to(static):
                    raise ValueError("recording intake must be separate from static files")
            if self.public_origin is None:
                raise ValueError("recording intake requires an explicit public_origin")
            if self.recording_owner is None:
                raise ValueError("recording intake requires an explicit ordinary owner binding")
        elif self.recording_intake_owner is not None:
            raise ValueError("recording_intake_owner requires recording_intake_root")
        elif self.recording_upload_trial_capacity is not None:
            raise ValueError("recording_upload_trial_capacity requires recording_intake_root")
        if self.module_settings_file is not None and (
            not self.module_settings_file.is_absolute()
            or ".." in self.module_settings_file.parts
            or not self.module_settings_file.name
            or self.module_settings_file in (self.model_settings_file, self.execution_journal)
        ):
            raise ValueError("module settings require a separate absolute file path")
        if self.authenticated_module_center and (
            self.test_no_auth
            or self.public_origin is None
            or httpx.URL(self.public_origin).host not in LOOPBACK_HOSTS
            or self.module_center_directory is None
            or any(
                sum(b.role == role and b.token is not None for b in self.bindings) != 1
                for role in ("user", "admin")
            )
        ):
            raise ValueError(
                "authenticated module center requires loopback and user/admin bindings"
            )
        if self.module_center_directory is not None and (
            not (
                self.authenticated_module_center
                or (self.test_no_auth and self.test_no_auth_role == "admin")
            )
            or not self.module_center_directory.is_absolute()
            or not self.module_center_directory.name
            or ".." in self.module_center_directory.parts
            or self.static_dir is None
        ):
            raise ValueError(
                "module center requires an explicit loopback administrator and directory"
            )
        trusted_modules = self.external_modules_directory
        runtime = self.external_modules_runtime_directory
        for directory in (trusted_modules, runtime):
            if directory is None:
                continue
            try:
                if (
                    directory.name
                    and directory.resolve(strict=True) == directory
                    and directory.is_dir()
                ):
                    continue
            except (OSError, RuntimeError):
                pass
            raise ValueError("external modules require canonical local directories")
        if runtime is not None and (
            trusted_modules is None
            or runtime.is_relative_to(trusted_modules)
            or trusted_modules.is_relative_to(runtime)
        ):
            raise ValueError("external module runtime must be separate from installed packages")
        if self.static_dir is not None and any(
            directory is not None
            and (
                directory.is_relative_to(self.static_dir.resolve())
                or self.static_dir.resolve().is_relative_to(directory)
            )
            for directory in (trusted_modules, runtime)
        ):
            raise ValueError("external module directories must be separate from static files")
        if self.static_dir is not None and not self.static_dir.is_dir():
            raise ValueError("static directory unavailable")
        return self

    @property
    def recording_owner(self) -> Binding | None:
        subject = self.recording_intake_owner
        if subject is None and len(self.bindings) == 1:
            subject = self.bindings[0].subject
        return next((b for b in self.bindings if b.role == "user" and b.subject == subject), None)

    @property
    def location_owner(self) -> Binding | None:
        return next(
            (
                b
                for b in self.bindings
                if b.role == "user" and b.subject == self.location_upload_owner
            ),
            None,
        )

    def authenticate(
        self, authorization: list[str], *, admin: bool = False, session: bool = False
    ) -> Binding | None:
        if self.test_no_auth:
            # Operator-configured localhost capabilities, selected BEFORE upstream I/O.
            # Only /me uses the configured session role. Business always uses user;
            # management uses admin only in explicit admin mode. Never retry another
            # binding on denial, union grants, or trust caller headers/parameters.
            role = "user"
            if self.test_no_auth_role == "admin" and (admin or session):
                role = "admin"
            return next(b for b in self.bindings if b.role == role)
        if len(authorization) != 1:
            return None
        value = authorization[0]
        if re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", value) is None:
            return None
        digest = hashlib.sha256(value[7:].encode("ascii")).digest()
        found = None
        for binding in self.bindings:
            if binding.token is None:
                continue
            expected = hashlib.sha256(binding.token.get_secret_value().encode("ascii")).digest()
            if hmac.compare_digest(digest, expected):
                found = binding
        return found
