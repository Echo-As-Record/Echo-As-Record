"""Independent channel settings; no legacy/deployment configuration fallback."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from ear_contracts.source_evidence import SOURCE_EVIDENCE

from .projection import PROJECTORS, Channel, ChannelError

PREFIX: dict[Channel, str] = {
    "legacy_ear": "EAR_CHANNEL_LEGACY_EAR_",
    "uploaded_recording": "EAR_CHANNEL_UPLOADED_RECORDING_",
    "librechat": "EAR_CHANNEL_LIBRECHAT_",
}

INTAKE_PATH = "/v1/source-evidence"
DEFAULT_ATTEMPTS = 3
DEFAULT_TIMEOUT = 10.0


def module_setting_declarations(channel: Channel) -> dict[str, dict[str, Any]]:
    """Settings-store register() field declarations; never includes raw credentials."""
    declarations = {
        "enabled": {
            "type": "boolean",
            "label": "Enabled",
            "default": False,
            "description": "Allow this adapter to submit evidence on its next invocation.",
        },
        "intake_url": {
            "type": "string",
            "label": "Intake URL",
            "default": "",
            "description": "Storage intake origin (HTTPS or loopback HTTP); empty is unconfigured.",
        },
        "intake_token": {
            "type": "credential_ref",
            "label": "Intake Bearer",
            "default": None,
            "description": "Reference to this channel's " + PREFIX[channel] + "INTAKE_TOKEN.",
        },
        "checkpoint_dir": {
            "type": "string",
            "label": "Checkpoint directory",
            "default": "",
            "description": "Absolute private checkpoint directory; empty is unconfigured.",
        },
        "attempts": {
            "type": "integer",
            "label": "Delivery attempts",
            "default": DEFAULT_ATTEMPTS,
            "description": "Total attempts per record.",
            "min": 1,
            "max": 5,
        },
        "timeout_seconds": {
            "type": "number",
            "label": "HTTP timeout",
            "default": DEFAULT_TIMEOUT,
            "description": "Per HTTP operation, in seconds.",
            "min": 0.1,
            "max": 60,
        },
    }
    return {name: {**spec, "apply": "restart"} for name, spec in declarations.items()}


def manifest() -> dict[str, Any]:
    return {
        "data_type": SOURCE_EVIDENCE,
        "intake_path": INTAKE_PATH,
        "modules": {
            channel: {
                "activation": "explicit_file_submission",
                "checkpoint_file": f"{channel}.sqlite3",
                "env_prefix": prefix,
                "settings": module_setting_declarations(channel),
            }
            for channel, prefix in PREFIX.items()
        },
    }


@dataclass(frozen=True, slots=True)
class ChannelConfig:
    channel: Channel
    intake_url: str
    token: str = field(repr=False)
    checkpoint_dir: Path
    attempts: int = DEFAULT_ATTEMPTS
    timeout: float = DEFAULT_TIMEOUT

    def __post_init__(self) -> None:
        try:
            url = httpx.URL(self.intake_url)
        except (ValueError, httpx.InvalidURL):
            raise ChannelError("invalid intake origin") from None
        if (
            not url.host
            or url.userinfo
            or url.raw_path != b"/"
            or url.fragment
            or not (
                url.scheme == "https"
                or (url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"})
            )
            or "?" in self.intake_url
            or "#" in self.intake_url
        ):
            raise ChannelError("invalid intake origin")
        object.__setattr__(self, "intake_url", str(url).rstrip("/"))
        if self.channel not in PROJECTORS or not self.checkpoint_dir.is_absolute():
            raise ChannelError("invalid channel or checkpoint directory")
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", self.token, re.ASCII):
            raise ChannelError("invalid module Bearer")
        if type(self.attempts) is not int or not 1 <= self.attempts <= 5:
            raise ChannelError("invalid attempt count")
        if not 0.1 <= self.timeout <= 60:
            raise ChannelError("invalid HTTP timeout")

    @classmethod
    def from_settings(
        cls, channel: Channel, values: Mapping[str, object], env: Mapping[str, str]
    ) -> ChannelConfig:
        reference = values.get("intake_token")
        # An operator may choose a reference, but not direct this lane to resolve
        # credentials from another channel or any arbitrary host secret.
        expected = PREFIX[channel] + "INTAKE_TOKEN"
        url, checkpoint = values.get("intake_url"), values.get("checkpoint_dir")
        attempts, timeout = values.get("attempts"), values.get("timeout_seconds")
        if (
            reference != "env:" + expected
            or not isinstance(url, str)
            or not url
            or not isinstance(checkpoint, str)
            or not checkpoint
            or type(attempts) is not int
            or not isinstance(timeout, (int, float))
            or isinstance(timeout, bool)
        ):
            raise ChannelError("this channel's central configuration is incomplete or invalid")
        token = env.get(expected, "")
        if not token or any(
            env.get(prefix + "INTAKE_TOKEN") == token
            for other, prefix in PREFIX.items()
            if other != channel
        ):
            raise ChannelError("missing or shared channel Bearer")
        return cls(channel, url, token, Path(checkpoint), attempts, timeout)

    @classmethod
    def from_env(cls, channel: Channel, env: Mapping[str, str]) -> ChannelConfig:
        prefix = PREFIX[channel]
        try:
            token = env[prefix + "INTAKE_TOKEN"]
            if any(
                env.get(other + "INTAKE_TOKEN") == token
                for other in PREFIX.values()
                if other != prefix
            ):
                raise ChannelError("intake token configured for more than one channel")
            return cls(
                channel,
                env[prefix + "INTAKE_URL"],
                token,
                Path(env[prefix + "CHECKPOINT_DIR"]),
                int(env.get(prefix + "ATTEMPTS", str(DEFAULT_ATTEMPTS))),
                float(env.get(prefix + "TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT))),
            )
        except (KeyError, ValueError):
            raise ChannelError("missing or invalid channel environment configuration") from None
