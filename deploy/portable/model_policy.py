"""Operator destination allowlist and per-account, HTTP-model-only provider socket."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Thread

from account_model_policy import approved_lane_bases
from ear_api.interaction_paths import require_private_settings_root
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.provider_port import PORT_TIMEOUT, handle, port_key
from provision_accounts import Lane, read_document

from .bridge import listener


def policy(path: Path) -> tuple[str, ...]:
    """Absent/empty is offline. Only exact canonical HTTPS bases, never a proxy or token."""
    require_private_settings_root(path.parent)
    document = read_document(path)
    if document is None:
        return ()
    if (
        set(document) != {"version", "approved_base_urls"}
        or type(document["version"]) is not int
        or document["version"] != 1
    ):
        raise ValueError("invalid private model policy")
    bases = document["approved_base_urls"]
    return approved_lane_bases(
        {"approved_base_urls": bases, "account_models_disabled": bases == []}
    )


@contextmanager
def serve_account_provider(lane: Lane, bases: Sequence[str]) -> Iterator[Path]:
    """No configuration or credentials in the worker grant. One local connection at a time."""
    require_private_settings_root(lane.root)
    require_private_settings_root(lane.profile_file.parent)
    provider = AccountProfileProvider(profile_file=lane.profile_file, approved_base_urls=bases)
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
