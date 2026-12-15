"""Host-owned destination policy, shared by managed admin and personal settings."""

from __future__ import annotations

import re
from dataclasses import dataclass
from threading import Lock
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import Request

from ear_api.directory_primitives import GatewayError, decode_json_object

SITE_MODEL_POLICY = "/v1/settings/model-policy"
# 32 canonical ASCII URLs of up to 2048 bytes plus the revision and JSON envelope.
POLICY_BODY_BYTES = 68 * 1024
_REVISION = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class SiteModelPolicy:
    revision: str
    approved_base_urls: tuple[str, ...]
    allow_public_https: bool

    @property
    def enabled(self) -> bool:
        return bool(self.approved_base_urls) or self.allow_public_https


class PolicyConflict(Exception):
    """The host rejected a stale revision without writing."""


class SiteModelPolicyStore(Protocol):
    def read(self) -> SiteModelPolicy: ...

    def update(
        self, expected_revision: str, approved_base_urls: tuple[str, ...], allow_public_https: bool
    ) -> SiteModelPolicy: ...


class _Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    approved_base_urls: list[str] = Field(max_length=32)
    allow_public_https: bool


def _validate_bases(bases: tuple[str, ...]) -> None:
    from ear_llm_gateway.account_profile import validate_model_base_url

    if len(bases) > 32 or len({validate_model_base_url(base) for base in bases}) != len(bases):
        raise ValueError("invalid model destinations")


def _checked(policy: SiteModelPolicy) -> SiteModelPolicy:
    if (
        not isinstance(policy, SiteModelPolicy)
        or not isinstance(policy.revision, str)
        or not _REVISION.fullmatch(policy.revision)
        or not isinstance(policy.approved_base_urls, tuple)
        or type(policy.allow_public_https) is not bool
    ):
        raise ValueError("invalid model policy")
    _validate_bases(policy.approved_base_urls)
    return policy


class LiveModelPolicy:
    def __init__(self, store: SiteModelPolicyStore) -> None:
        self._store = store
        # Serialize HTTP changes with personal saves in this app. The host still
        # owns atomic CAS across processes and admission at actual send time.
        self.lock = Lock()

    def read(self) -> SiteModelPolicy:
        try:
            return _checked(self._store.read())
        except (OSError, ValueError):
            raise GatewayError(503, "model_policy_unavailable") from None

    def _update(self, request: Request) -> SiteModelPolicy:
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            raise GatewayError(415, "json_required")
        # Unlike ordinary settings, expected_revision is a digest, not an integer.
        data = decode_json_object(request.scope["ear_api.body"], max_bytes=POLICY_BODY_BYTES)
        change = _Change.model_validate(data)
        bases = tuple(change.approved_base_urls)
        _validate_bases(bases)
        try:
            with self.lock:
                updated = self._store.update(
                    change.expected_revision, bases, change.allow_public_https
                )
        except PolicyConflict:
            raise GatewayError(409, "model_policy_conflict") from None
        except OSError:
            raise GatewayError(503, "model_policy_unavailable") from None
        try:
            return _checked(updated)
        except ValueError:
            raise GatewayError(503, "model_policy_unavailable") from None

    def handle(self, request: Request) -> dict:
        policy = self.read() if request.method == "GET" else self._update(request)
        return {
            "revision": policy.revision,
            "approved_base_urls": policy.approved_base_urls,
            "allow_public_https": policy.allow_public_https,
        }
