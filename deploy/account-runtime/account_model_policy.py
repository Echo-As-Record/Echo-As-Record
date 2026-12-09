"""Trusted lane model policy: no implicit provider, even if a stale profile exists."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Never

if TYPE_CHECKING:
    from ear_llm_gateway.models import CallPreparingProvider, CallRequest


def approved_lane_bases(config: dict) -> tuple[str, ...]:
    from ear_llm_gateway.account_profile import validate_model_base_url

    bases = config.get("approved_base_urls")
    disabled = config.get("account_models_disabled", False)
    if (
        not isinstance(bases, list)
        or type(disabled) is not bool
        or disabled == bool(bases)
        or len(bases) > 32
    ):
        raise ValueError("invalid lane model policy")
    approved = tuple(validate_model_base_url(base) for base in bases)
    if len(set(approved)) != len(approved):
        raise ValueError("duplicate approved model base URL")
    return approved


class _ModelsDisabled:
    def prepare_call(self, call: CallRequest, *, timeout: float) -> Never:
        from ear_llm_gateway.models import GatewayError

        raise GatewayError(503, "account_model_unavailable")


def lane_provider(profile_file: Path, config: dict) -> CallPreparingProvider:
    from ear_llm_gateway.account_profile import AccountProfileProvider

    bases = approved_lane_bases(config)
    if not bases:
        # No profile I/O, client construction or dispatch in this mode.
        return _ModelsDisabled()
    return AccountProfileProvider(profile_file=profile_file, approved_base_urls=bases)
