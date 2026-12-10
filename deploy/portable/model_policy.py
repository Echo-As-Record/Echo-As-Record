"""Operator destination allowlist and per-account, HTTP-model-only provider socket."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread

from account_model_policy import approved_lane_bases
from ear_api.interaction_paths import require_private_settings_root
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.provider_port import PORT_TIMEOUT, handle, port_key
from provision_accounts import Lane, read_document

from .bridge import listener


@dataclass(frozen=True)
class ModelPolicy:
    bases: tuple[str, ...] = ()
    allow_public_https: bool = False

    @property
    def enabled(self) -> bool:
        return self.allow_public_https or bool(self.bases)


def policy(path: Path) -> ModelPolicy:
    """No file is offline. Never reinterpret an empty v1 list as public egress."""
    require_private_settings_root(path.parent)
    document = read_document(path)
    if document is None:
        return ModelPolicy()
    version = document.get("version")
    if type(version) is not int:
        raise ValueError("invalid private model policy")
    fields = {"version", "approved_base_urls"}
    if version == 2:
        fields.add("allow_public_https")
    if (
        version not in (1, 2)
        or set(document) != fields
        or type(document.get("allow_public_https", False)) is not bool
    ):
        raise ValueError("invalid private model policy")
    bases = document["approved_base_urls"]
    approved = approved_lane_bases(
        {"approved_base_urls": bases, "account_models_disabled": bases == []}
    )
    return ModelPolicy(approved, document.get("allow_public_https", False))


@contextmanager
def serve_account_provider(lane: Lane, access: ModelPolicy) -> Iterator[Path]:
    """No configuration or credentials in the worker grant. One local connection at a time."""
    require_private_settings_root(lane.root)
    require_private_settings_root(lane.profile_file.parent)
    if not access.enabled:
        raise ValueError("model access is disabled")
    provider = AccountProfileProvider(
        profile_file=lane.profile_file,
        approved_base_urls=access.bases,
        allow_public_https=access.allow_public_https,
    )
    key = port_key(lane.plan.pg_password)
    endpoint = lane.root / "model-provider.sock"
    with listener(endpoint) as sock:
        sock.settimeout(0.25)
        stop = Event()

        def serve() -> None:
            while not stop.is_set():
                try:
                    stream, _ = sock.accept()
                except TimeoutError:
                    continue
                # EOF only. Never log user text, keys, paths or provider error strings.
                with stream, suppress(Exception):
                    handle(stream, provider, key)

        thread = Thread(target=serve, name="ear-model-provider", daemon=True)
        thread.start()
        try:
            yield endpoint
        finally:
            stop.set()
            thread.join(timeout=PORT_TIMEOUT + 12)
            if thread.is_alive():
                raise RuntimeError("account model provider did not drain")
