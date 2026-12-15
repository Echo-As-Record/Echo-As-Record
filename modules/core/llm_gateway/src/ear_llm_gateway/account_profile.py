"""Resolve a private, account-local OpenAI-compatible profile for each logical call."""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Callable, Collection, Sequence
from functools import partial

import httpx

from ear_llm_gateway.models import CallRequest, GatewayError, PreparedCall
from ear_llm_gateway.openai_compatible import (
    _OpenAIChatProvider,
    valid_model_id,
)
from ear_llm_gateway.output_json import strict_json
from ear_llm_gateway.public_https import public_name

_MAX_PROFILE_BYTES = 16 * 1024
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_TLD = r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?"
_BASE = re.compile(
    rf"https://(?P<host>(?:{_LABEL}\.)+{_TLD})"
    r"(?::(?P<port>[1-9][0-9]{0,4}))?(?P<path>(?:/[A-Za-z0-9._~-]+)*)"
)


def validate_model_base_url(value: object) -> str:
    """Return the exact canonical HTTPS base, or raise without exposing its value."""
    match = _BASE.fullmatch(value) if isinstance(value, str) and len(value) <= 2048 else None
    if not isinstance(value, str) or match is None:
        raise ValueError("invalid_model_base_url")
    host, port, path = match.group("host", "port", "path")
    if (
        len(host) > 253
        or (port and (int(port) == 443 or int(port) > 65535))
        or any(part in {".", ".."} for part in path.split("/"))
    ):
        raise ValueError("invalid_model_base_url")
    return value


def validate_account_model_base_url(
    value: object, approved_base_urls: Collection[str], *, allow_public_https: bool = False
) -> str:
    """Static admission only. DNS and public IP checks run on the actual send, not on save."""
    base = validate_model_base_url(value)
    if type(allow_public_https) is not bool or isinstance(approved_base_urls, (str, bytes)):
        raise ValueError("invalid_account_model_configuration")
    if base not in approved_base_urls and (
        not allow_public_https or not public_name(httpx.URL(base).raw_host.decode("ascii"))
    ):
        raise ValueError("account_model_base_not_approved")
    return base


def _read_profile(path: str) -> bytes:
    # Host config owns the path and directory. Never follow a substituted leaf
    # or block opening a FIFO; validate and read only from the opened inode.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_uid != os.geteuid()
            or before.st_nlink != 1
            or before.st_size > _MAX_PROFILE_BYTES
        ):
            raise ValueError("invalid_account_model_profile")
        raw = handle.read(_MAX_PROFILE_BYTES + 1)
        after = os.fstat(handle.fileno())
        if (
            len(raw) != before.st_size
            or before.st_size != after.st_size
            or before.st_ctime_ns != after.st_ctime_ns
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            raise ValueError("invalid_account_model_profile")
    return raw


class AccountProfileProvider:
    """A trusted profile reference, bound to one separately composed Gateway."""

    def __init__(
        self,
        *,
        profile_file: str | os.PathLike[str],
        approved_base_urls: Sequence[str],
        allow_public_https: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        send_guard: Callable[[], None] | None = None,
    ):
        path = os.fspath(profile_file)
        if (
            not isinstance(path, str)
            or not os.path.isabs(path)
            or "\x00" in path
            or isinstance(approved_base_urls, (str, bytes))
            or type(allow_public_https) is not bool
            or (not approved_base_urls and not allow_public_https)
        ):
            raise ValueError("invalid_account_model_configuration")
        self._profile_file = path
        self._send_guard = send_guard
        self._allow_public_https = allow_public_https
        self._approved_bases = frozenset(validate_model_base_url(url) for url in approved_base_urls)
        self._transport = transport  # Trusted offline injection only.
        # HTTPX INFO includes URLs; httpcore DEBUG can contain raw response
        # headers/exception values. Never enable those logs for this runtime.
        for name in ("httpx", "httpcore"):
            log = logging.getLogger(name)
            log.setLevel(max(log.level, logging.WARNING))

    def _resolve(self) -> tuple[str, int, _OpenAIChatProvider]:
        try:
            profile = strict_json(_read_profile(self._profile_file))
            if not isinstance(profile, dict) or set(profile) != {
                "base_url",
                "api_key",
                "model",
                "revision",
            }:
                raise ValueError
            base = validate_account_model_base_url(
                profile["base_url"],
                self._approved_bases,
                allow_public_https=self._allow_public_https,
            )
            model, credential, revision = profile["model"], profile["api_key"], profile["revision"]
            if (
                not isinstance(model, str)
                or not valid_model_id(model)
                or not isinstance(credential, str)
                or credential in model  # A model ID is durable audit metadata, never a key.
                or type(revision) is not int
                or not 1 <= revision <= (1 << 63) - 1
            ):
                raise ValueError
            provider = _OpenAIChatProvider(
                credential,
                chat_url=base + "/chat/completions",
                public_only=base not in self._approved_bases,
                transport=self._transport,
                send_guard=self._send_guard,
            )
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        else:
            return model, revision, provider
        # No exception chain: parsers may retain the original credential or path.
        raise GatewayError(503, "account_model_unavailable")

    def describe(self) -> tuple[str, int]:
        """Validate the complete current profile locally; never probe a provider by sending text."""
        model, revision, _ = self._resolve()
        return model, revision

    def prepare_version(self, call: CallRequest, *, timeout: float) -> tuple[int, PreparedCall]:
        if call.model != "default":
            raise GatewayError(422, "unknown_model_alias")
        model, revision, provider = self._resolve()
        provider.admit(call, model=model, timeout=timeout)
        return revision, PreparedCall(
            model, partial(provider.complete, call, model=model, timeout=timeout)
        )

    def prepare_call(self, call: CallRequest, *, timeout: float) -> PreparedCall:
        return self.prepare_version(call, timeout=timeout)[1]
