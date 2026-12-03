"""Read-only, trusted existing-household bindings; never a provisioning recipe.

A protected manifest pins reviewed resource metadata and unchanged worker configs.
Storage identity is mandatory; module resources may be prepared incrementally.
It proves initialized bindings, NOT live service ownership or exclusive dispatch.
Effectful runtime work additionally needs a live verifier and locked admission.
Run verification in the namespace that can read these resources; never
relax DAC or copy credentials to make a host-side check succeed.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Annotated, Literal

import httpx
from ear_api.config import Settings
from ear_api.dynamic_accounts import endpoint
from ear_api.interaction_paths import _directory
from ear_api.models import load_json_object
from ear_api.private_settings import PrivateSettingsFile
from pydantic import BaseModel, ConfigDict, Field, model_validator

_ERROR = "existing account binding unavailable"
_LIMIT = 65536
# Wire budget includes the trailing newline. Keep equal to backend _REPLY_LIMIT;
# a regression test pins that cross-module contract without importing host-only
# backend dependencies into the mapped helper bundle. Never truncate accounts.
CATALOG_REPLY_LIMIT = 8192
_Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
_IDENTITIES = {"consumer", "journal_namespace", "recording_cutoff"}
_ROLES = {
    "storage_config": "file",
    "recording_config": "file",
    "extraction_config": "file",
    "spool": "directory",
    "spool_db": "file",
    "extraction_state": "directory",
    "extraction_identity": "file",
    "extraction_lock": "file",
    "gateway_journal": "file",
    "profile_directory": "directory",
}
_LEGACY_ROLES = frozenset(_ROLES)
_ROLES.update({"spool_lock": "file", "spool_blobs": "directory"})
_MODULE_ROLES = {
    "storage": {"storage_config"},
    "recording": {"recording_config", "spool", "spool_db"},
    "extraction": {
        "extraction_config",
        "extraction_state",
        "extraction_identity",
        "extraction_lock",
    },
    "gateway": {"gateway_journal", "profile_directory"},
}
_CONFIGS = {"storage_config", "recording_config", "extraction_config", "extraction_identity"}


class ExistingBindingError(ValueError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class ResourcePin(_Strict):
    path: str = Field(min_length=1, max_length=4096, repr=False)
    kind: Literal["file", "directory"]
    device: int = Field(ge=0)
    inode: int = Field(gt=0)
    uid: int = Field(ge=0)
    gid: int = Field(ge=0)
    mode: int = Field(ge=0, le=0o777)
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", repr=False)

    @model_validator(mode="after")
    def canonical(self):
        path = Path(self.path)
        if path.anchor != "/" or str(path) != self.path or ".." in path.parts:
            raise ValueError(_ERROR)
        if self.mode != (0o700 if self.kind == "directory" else 0o600):
            raise ValueError(_ERROR)
        return self

    def verify(self) -> None:
        path = Path(self.path)
        # Walk every parent without symlinks. Only stat payload/state files;
        # never open SQLite, enumerate recordings, or read a journal's content.
        with _directory(path.parent, trusted_parents=True) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        kind = stat.S_ISDIR if self.kind == "directory" else stat.S_ISREG
        if not kind(info.st_mode) or (
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            stat.S_IMODE(info.st_mode),
        ) != (self.device, self.inode, self.uid, self.gid, self.mode):
            raise ExistingBindingError(_ERROR)
        if self.kind == "file" and info.st_nlink != 1:
            raise ExistingBindingError(_ERROR)


def _read(path: Path) -> bytes:
    if not path.name or path.anchor != "/" or path.resolve() != path:
        raise ExistingBindingError(_ERROR)
    store = PrivateSettingsFile(path, _LIMIT, "existing_binding_unavailable", trusted_parents=True)
    with store.locked(write=False) as fd:
        raw = store.read(fd)
    if raw is None:
        raise ExistingBindingError(_ERROR)
    return raw


def account_digest(account: Settings) -> str:
    """Pin all static API settings, excluding only replaced frontend bearers."""
    data = account.model_dump(mode="json")
    for item, binding in zip(data["bindings"], account.bindings, strict=True):
        if binding.role == "user":
            item.pop("token", None)
        elif binding.token is not None:
            item["token"] = hashlib.sha256(
                binding.token.get_secret_value().encode("ascii")
            ).hexdigest()
        item["storage_token"] = hashlib.sha256(
            binding.storage_token.get_secret_value().encode("ascii")
        ).hexdigest()
    if account.location_upload_storage_token is not None:
        data["location_upload_storage_token"] = hashlib.sha256(
            account.location_upload_storage_token.get_secret_value().encode("ascii")
        ).hexdigest()
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class ModuleBinding(_Strict):
    """Protected operator policy; missing resources NEVER imply disabled.

    Pending resources may be added incrementally, not fresh-recreated. None is
    UNKNOWN. This deployment ceiling does not replace account module controls.
    """

    state: Literal["bound", "pending"]
    enabled: bool | None = None


class ExistingBinding(_Strict):
    kind: Literal["existing"]
    subject: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    api_sha256: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    storage_url: str = Field(min_length=1, max_length=2048, repr=False)
    gateway_url: str | None = Field(default=None, min_length=1, max_length=2048, repr=False)
    consumer: str | None = Field(default=None, min_length=1, max_length=128)
    journal_namespace: str | None = Field(default=None, min_length=1, max_length=128)
    resources: dict[str, ResourcePin] = Field(repr=False)

    modules: dict[str, ModuleBinding] | None = None
    recording_cutoff: int | None = Field(default=None, ge=0)

    def module(self, name: str) -> ModuleBinding:
        if self.modules is None:
            return ModuleBinding(state="bound", enabled=True if name == "storage" else None)
        return self.modules[name]

    @model_validator(mode="after")
    def complete(self):
        if self.resources.keys() - _ROLES.keys():
            raise ValueError(_ERROR)
        if self.modules is None and self.resources.keys() != _LEGACY_ROLES:
            raise ValueError(_ERROR)
        if self.modules is not None and self.modules.keys() != _MODULE_ROLES.keys():
            raise ValueError(_ERROR)
        if self.module("storage") != ModuleBinding(state="bound", enabled=True):
            raise ValueError(_ERROR)
        for module, roles in _MODULE_ROLES.items():
            if self.module(module).state == "bound" and not roles <= self.resources.keys():
                raise ValueError(_ERROR)
        if self.module("gateway").state == "bound" and self.gateway_url is None:
            raise ValueError(_ERROR)
        if self.module("extraction").state == "bound" and any(
            v is None for v in (self.gateway_url, self.consumer, self.journal_namespace)
        ):
            raise ValueError(_ERROR)
        for name, pin in self.resources.items():
            if pin.kind != _ROLES[name] or (pin.sha256 is not None) != (name in _CONFIGS):
                raise ValueError(_ERROR)
        for address in (self.storage_url, self.gateway_url):
            if address is None:
                continue
            url = httpx.URL(address)
            if (
                any(c in "?#" or ord(c) <= 32 or ord(c) == 127 for c in address)
                or url.scheme not in {"http", "https"}
                or not url.host
                or url.userinfo
                or url.raw_path != b"/"
            ):
                raise ValueError(_ERROR)
        for role, parent, name in (
            ("spool_db", "spool", "intake.sqlite3"),
            ("spool_lock", "spool", "worker.lock"),
            ("spool_blobs", "spool", "blobs"),
            ("extraction_identity", "extraction_state", "identity.json"),
            ("extraction_lock", "extraction_state", "runtime.lock"),
        ):
            if role in self.resources and (
                parent not in self.resources
                or Path(self.resources[role].path) != Path(self.resources[parent].path) / name
            ):
                raise ValueError(_ERROR)
        return self

    @property
    def endpoints(self) -> tuple[tuple[str, int], ...]:
        return tuple(
            endpoint(url) for url in (self.storage_url, self.gateway_url) if url is not None
        )

    def verify(self, account: Settings) -> None:
        users = [binding.subject for binding in account.bindings if binding.role == "user"]
        if (
            users != [self.subject]
            or account_digest(account) != self.api_sha256
            or account.storage_url != self.storage_url
            or (
                "spool" in self.resources
                and (
                    str(account.recording_intake_root) != self.resources["spool"].path
                    or account.recording_intake_owner != self.subject
                )
            )
        ):
            raise ExistingBindingError(_ERROR)
        configs = {}
        for name, pin in self.resources.items():
            pin.verify()
            if name in _CONFIGS:
                raw = _read(Path(pin.path))
                if hashlib.sha256(raw).hexdigest() != pin.sha256:
                    raise ExistingBindingError(_ERROR)
                configs[name] = load_json_object(raw, max_bytes=_LIMIT, authority=False)
                pin.verify()
        # Compare the retained config, not fresh-lane naming conventions. The
        # complete digest also preserves Publisher identity, rules and switches.
        recording = configs.get("recording_config")
        extraction = configs.get("extraction_config")
        if "extraction_identity" in configs and all(
            value is not None for value in (self.consumer, self.journal_namespace)
        ):
            identity = hashlib.sha256(
                json.dumps(
                    ["extraction", self.consumer, self.journal_namespace, self.storage_url]
                ).encode()
            ).hexdigest()
            if configs["extraction_identity"] != {"binding": identity}:
                raise ExistingBindingError(_ERROR)
        if recording is not None and (
            recording.get("storage_url") != self.storage_url
            or (
                "spool" in self.resources
                and recording.get("spool_root") != self.resources["spool"].path
            )
        ):
            raise ExistingBindingError(_ERROR)
        expected = {"module": "extraction", "storage_url": self.storage_url}
        for key in ("gateway_url", "consumer", "journal_namespace"):
            value = getattr(self, key)
            if value is not None:
                expected[key] = value
        if "extraction_state" in self.resources:
            expected["state_dir"] = self.resources["extraction_state"].path
        if extraction is not None and any(extraction.get(k) != v for k, v in expected.items()):
            raise ExistingBindingError(_ERROR)

    def extends(self, previous: ExistingBinding) -> bool:
        """Monotonic preparation; rotation/replacement needs separate review.

        Across restarts the protected original manifest is the trust root, not
        an automatically discovered resource or a freshly generated identity.
        """
        return (
            self.subject == previous.subject
            and self.storage_url == previous.storage_url
            and all(self.resources.get(k) == v for k, v in previous.resources.items())
            and all(
                getattr(previous, key) is None or getattr(self, key) == getattr(previous, key)
                for key in ("gateway_url", "consumer", "journal_namespace", "recording_cutoff")
            )
            and all(
                previous.module(name).state != "bound" or self.module(name).state == "bound"
                for name in _MODULE_ROLES
            )
        )


class CatalogBinding(_Strict):
    """Opaque host evidence, not a resource recipe or permission to execute.

    Keep listener origins for existing/fresh collision checks. Hash resource pins
    and optional identities individually to preserve monotonic-extension checks;
    the full fingerprint detects *all* drift (including policy and API settings).
    Actual resources are still verified in the authorized namespace on every load.
    """

    subject: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    fingerprint: _Digest
    storage_url: str = Field(min_length=1, max_length=2048, repr=False)
    gateway_url: str | None = Field(default=None, min_length=1, max_length=2048, repr=False)
    resources: dict[str, _Digest] = Field(repr=False)
    identities: dict[str, _Digest] = Field(repr=False)
    bound: list[Literal["storage", "recording", "gateway", "extraction"]]

    @model_validator(mode="after")
    def complete(self):
        if (
            self.resources.keys() - _ROLES.keys()
            or self.identities.keys() - _IDENTITIES
            or "storage" not in self.bound
            or len(set(self.bound)) != len(self.bound)
            or any(not _MODULE_ROLES[name] <= self.resources.keys() for name in self.bound)
            or ("gateway" in self.bound and self.gateway_url is None)
            or (
                "extraction" in self.bound
                and (
                    self.gateway_url is None
                    or not {"consumer", "journal_namespace"} <= self.identities.keys()
                )
            )
        ):
            raise ExistingBindingError(_ERROR)
        for address in (self.storage_url, self.gateway_url):
            if address is None:
                continue
            url = httpx.URL(address)
            if (
                any(c in "?#" or ord(c) <= 32 or ord(c) == 127 for c in address)
                or url.scheme not in {"http", "https"}
                or not url.host
                or url.userinfo
                or url.raw_path != b"/"
            ):
                raise ExistingBindingError(_ERROR)
        return self

    @classmethod
    def from_binding(cls, binding: ExistingBinding) -> CatalogBinding:
        def digest(value: object) -> str:
            return hashlib.sha256(
                json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()

        return cls(
            subject=binding.subject,
            fingerprint=digest(binding.model_dump(mode="json")),
            storage_url=binding.storage_url,
            gateway_url=binding.gateway_url,
            resources={k: digest(v.model_dump(mode="json")) for k, v in binding.resources.items()},
            identities={
                key: digest(getattr(binding, key))
                for key in sorted(_IDENTITIES)
                if getattr(binding, key) is not None
            },
            bound=[
                name
                for name in ("storage", "recording", "gateway", "extraction")
                if binding.module(name).state == "bound"
            ],
        )

    @property
    def endpoints(self) -> tuple[tuple[str, int], ...]:
        return tuple(
            endpoint(url) for url in (self.storage_url, self.gateway_url) if url is not None
        )

    def extends(self, previous: CatalogBinding) -> bool:
        return (
            self.subject == previous.subject
            and self.storage_url == previous.storage_url
            and (previous.gateway_url is None or self.gateway_url == previous.gateway_url)
            and all(self.resources.get(k) == v for k, v in previous.resources.items())
            and all(self.identities.get(k) == v for k, v in previous.identities.items())
            and set(previous.bound) <= set(self.bound)
        )


def encode_catalog(reply: dict) -> bytes:
    """Exact bounded stdout frame, shared by load/pre-publication and transport."""
    raw = (json.dumps(reply, separators=(",", ":")) + "\n").encode()
    if len(raw) > CATALOG_REPLY_LIMIT:
        raise ExistingBindingError(_ERROR)
    return raw


def catalog_reply(bindings: dict[str, ExistingBinding], api_sha256: str = "0" * 64) -> dict:
    if len(bindings) != 2 or any(subject != b.subject for subject, b in bindings.items()):
        raise ExistingBindingError(_ERROR)
    reply = {
        "version": 2,
        "api_sha256": api_sha256,
        "accounts": [
            CatalogBinding.from_binding(bindings[s]).model_dump(mode="json")
            for s in sorted(bindings)
        ],
    }
    encode_catalog(reply)
    return reply


class _Manifest(_Strict):
    version: int = Field(ge=1, le=1)
    accounts: list[ExistingBinding] = Field(min_length=2, max_length=2)


class ExistingAccounts:
    """Explicit two-static-account trust root, separate from fresh descriptors.

    No executable, ready boolean or permission override is accepted in JSON.
    Every load revalidates both households, including inactive reserved resources.
    """

    def __init__(self, path: Path, accounts: tuple[Settings, ...]):
        self.path = path
        self.accounts = {
            binding.subject: account
            for account in accounts
            for binding in account.bindings
            if binding.role == "user"
        }
        if len(accounts) != 2 or len(self.accounts) != 2:
            raise ExistingBindingError(_ERROR)
        self.subjects = frozenset(self.accounts)
        self._previous: dict[str, ExistingBinding] = {}

    def load(self) -> dict[str, ExistingBinding]:
        try:
            raw = _read(self.path)
            document = _Manifest.model_validate(
                load_json_object(raw, max_bytes=_LIMIT, authority=False)
            )
            bindings = {entry.subject: entry for entry in document.accounts}
            if bindings.keys() != self.subjects:
                raise ExistingBindingError(_ERROR)
            # Reject an untransportable candidate before verification/publication
            # or advancing _previous. Migration already calls load before staging
            # and again before publishing; incremental callers get the same gate.
            catalog_reply(bindings)
            endpoints, identities, paths = set(), set(), set()
            for subject, binding in bindings.items():
                binding.verify(self.accounts[subject])
                for listener in binding.endpoints:
                    if listener in endpoints:
                        raise ExistingBindingError(_ERROR)
                    endpoints.add(listener)
                for pin in binding.resources.values():
                    identity, path = (pin.device, pin.inode), Path(pin.path)
                    if identity in identities or path in paths:
                        raise ExistingBindingError(_ERROR)
                    identities.add(identity)
                current = {Path(pin.path) for pin in binding.resources.values()}
                if any(a.is_relative_to(b) or b.is_relative_to(a) for a in current for b in paths):
                    raise ExistingBindingError(_ERROR)
                paths.update(current)
            if _read(self.path) != raw or any(
                not bindings[s].extends(old) for s, old in self._previous.items()
            ):
                raise ExistingBindingError(_ERROR)
            self._previous = bindings
            return bindings
        except Exception:
            raise ExistingBindingError(_ERROR) from None
