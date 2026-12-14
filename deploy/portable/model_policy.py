"""One live, host-only destination policy shared by the API and all private model ports."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Thread

from account_model_policy import approved_lane_bases
from ear_api.directory_primitives import GatewayError, decode_json_object
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.private_settings import PrivateSettingsFile
from ear_api.site_model_policy import PolicyConflict, SiteModelPolicy
from ear_llm_gateway.account_profile import AccountProfileProvider
from ear_llm_gateway.provider_port import PORT_TIMEOUT, handle, port_key
from provision_accounts import Lane

from .bridge import listener

_LIMIT = 128 * 1024
_MISSING = hashlib.sha256(b"missing").hexdigest()


def _parse(document: dict, revision: str) -> SiteModelPolicy:
    version = document.get("version")
    fields = {"version", "approved_base_urls"}
    if version == 2:
        fields.add("allow_public_https")
    if (
        type(version) is not int
        or version not in (1, 2)
        or set(document) != fields
        or type(document.get("allow_public_https", False)) is not bool
    ):
        raise ValueError("invalid private model policy")
    bases = document["approved_base_urls"]
    approved = approved_lane_bases(
        {"approved_base_urls": bases, "account_models_disabled": bases == []}
    )
    return SiteModelPolicy(revision, approved, document.get("allow_public_https", False))


class ModelPolicyFile:
    """CAS on the original v1/v2 file. Never cache a last-known-good permission."""

    def __init__(self, path: Path):
        self._file = PrivateSettingsFile(
            path, _LIMIT, "model_policy_unavailable", trusted_parents=True
        )

    @classmethod
    def compose(cls, personal: Path, legacy: Path) -> ModelPolicyFile:
        # /state/config is a read-only submount. Import its original policy once,
        # never on a missing live file: deleting a policy must revoke, not restore.
        require_private_settings_root(personal)
        root = personal / "model-access"
        store = cls(root / "model-policy.json")
        try:
            root.lstat()
        except FileNotFoundError:
            initial = cls(legacy).read()
            # Exclusive creation: a concurrent bootstrap must not overwrite a
            # newer revocation. Incomplete imports stay offline, not replayed.
            with _directory(personal, trusted_parents=True) as fd:
                os.mkdir(root.name, mode=0o700, dir_fd=fd)
                os.fsync(fd)
            if initial.enabled:
                store.update(_MISSING, initial.approved_base_urls, initial.allow_public_https)
        require_private_settings_root(root)
        return store

    def _read(self, directory: int) -> SiteModelPolicy:
        raw = self._file.read(directory)
        if raw is None:
            return SiteModelPolicy(_MISSING, (), False)
        # Include the file generation so revoke + re-approve cannot revive an
        # earlier form or queued request. Keep the on-disk v2 schema unchanged.
        meta = os.stat(self._file.path.name, dir_fd=directory, follow_symlinks=False)
        tag = f"{meta.st_dev}:{meta.st_ino}:{meta.st_ctime_ns}:".encode()
        return _parse(
            decode_json_object(raw, max_bytes=_LIMIT), hashlib.sha256(tag + raw).hexdigest()
        )

    @contextmanager
    def _locked(self, *, write: bool) -> Iterator[int]:
        try:
            require_private_settings_root(self._file.path.parent)
            with self._file.locked(write=write) as directory:
                yield directory
        except (GatewayError, ValueError, OSError, RuntimeError):
            raise OSError("model policy unavailable") from None

    def read(self) -> SiteModelPolicy:
        with self._locked(write=False) as directory:
            return self._read(directory)

    def update(
        self, expected_revision: str, approved_base_urls: tuple[str, ...], allow_public_https: bool
    ) -> SiteModelPolicy:
        document = {
            "version": 2,
            "approved_base_urls": list(approved_base_urls),
            "allow_public_https": allow_public_https,
        }
        _parse(document, expected_revision)  # validate new input separately from damaged state
        with self._locked(write=True) as directory:
            before = self._read(directory)
            if before.revision != expected_revision:
                raise PolicyConflict
            if (before.approved_base_urls, before.allow_public_https) == (
                approved_base_urls,
                allow_public_https,
            ):
                return before
            self._file.write(
                directory, (json.dumps(document, separators=(",", ":")) + "\n").encode()
            )
            return self._read(directory)


@contextmanager
def serve_account_provider(lane: Lane, access: ModelPolicyFile) -> Iterator[Path]:
    """Keep IPC, not egress permission, for the lifetime of a granted worker."""
    require_private_settings_root(lane.root)
    require_private_settings_root(lane.profile_file.parent)

    def resolve() -> tuple[str, AccountProfileProvider]:
        snapshot = access.read()
        if not snapshot.enabled:
            raise PermissionError("model access is disabled")

        def check() -> None:
            if access.read().revision != snapshot.revision:
                raise PermissionError("model policy changed")

        return snapshot.revision, AccountProfileProvider(
            profile_file=lane.profile_file,
            approved_base_urls=snapshot.approved_base_urls,
            allow_public_https=snapshot.allow_public_https,
            send_guard=check,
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
                    handle(stream, resolve, key)

        thread = Thread(target=serve, name="ear-model-provider", daemon=True)
        thread.start()
        try:
            yield endpoint
        finally:
            stop.set()
            thread.join(timeout=PORT_TIMEOUT + 12)
            if thread.is_alive():
                raise RuntimeError("account model provider did not drain")
