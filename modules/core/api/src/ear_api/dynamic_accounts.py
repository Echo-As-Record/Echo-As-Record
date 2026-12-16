"""Host-published personal lanes; nothing in this registry is browser-configurable."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import socket
import sqlite3
import stat
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ear_api import builtins
from ear_api.config import Settings
from ear_api.interaction_paths import (
    _coordinates,
    _mount_id,
    _mounts,
    _require_no_nested_mounts,
    require_disjoint_settings,
)
from ear_api.models import decode_json_object
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

UNAVAILABLE = "personal_lane_unavailable"
_FILE_LIMIT = 16 * 1024
_SPOOL_DATABASE = "intake.sqlite3"
_FILE_NAME = re.compile(r"([a-z0-9][a-z0-9_-]{0,31})\.json")
_TEMP_NAME = re.compile(r"\.ear-settings-[a-f0-9]{32}\.tmp")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
# No system settings, execution, external modules, unauthenticated modes, or
# extra credential channels. Shared presentation is always the configured one.
_ACCOUNT_FIELDS = frozenset(
    {
        "storage_url",
        "bindings",
        "public_origin",
        "static_dir",
        "recording_intake_root",
        "recording_intake_owner",
        "recording_upload_max_bytes",
        "recording_upload_timeout",
        "recording_upload_trial_capacity",
        "source_evidence_read",
        "chat_evidence_read",
        "timeout",
        "max_body_bytes",
        "body_timeout",
    }
)


def endpoint(address: str) -> tuple[str, int]:
    """Reject obvious aliases; the host must provision truly independent listeners."""
    url = httpx.URL(address)
    host = url.host.lower().rstrip(".")
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            # POSIX connectors accept legacy short, octal, and hex IPv4 spellings.
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return host, port
    if isinstance(ip, ipaddress.IPv6Address):
        ip = ip.ipv4_mapped or ip
    return ("localhost" if ip.is_loopback else str(ip)), port


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("ascii")).digest()


class _Document(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    version: int = Field(strict=True, ge=1, le=2)
    claim: str | None = Field(default=None, pattern=r"^[0-9a-f]{24}$")
    account: Settings
    model_profile_file: Path


@dataclass(frozen=True)
class DynamicBinding:
    document: _Document = field(repr=False)
    listener: tuple[str, int] = field(repr=False)
    digests: frozenset[bytes] = field(repr=False)

    # Hash the protected descriptor exactly as published; pin it across API restarts.
    source_sha256: str = field(repr=False, compare=False)

    @property
    def keys(self) -> tuple[tuple[str, int] | bytes, ...]:
        return (self.listener, *self.digests)


@dataclass(frozen=True)
class BindingView:
    lanes: dict[str, DynamicBinding] = field(repr=False)
    withdrawn: frozenset[str] = field(default_factory=frozenset, repr=False)


_Identity = tuple[int, int, int]


def _private_file(info: os.stat_result) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
    )


def _check_file(path: Path, *, optional: bool = False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    if not _private_file(info):
        raise ValueError("unsafe runtime resource file")
    return info


class DynamicAccounts:
    def __init__(
        self,
        bindings: Path,
        resources: Path,
        static_accounts: tuple[Settings, ...],
        static_digests: tuple[bytes, ...],
        *,
        shared: Settings | None = None,
        portable: bool = False,
    ) -> None:
        self._portable = portable
        self._bindings = bindings
        self._resources = resources
        if static_accounts:
            if shared is not None:
                raise ValueError("static accounts cannot override shared presentation")
            self._shared = static_accounts[0]
        else:
            if shared is None or shared.bindings or shared.public_origin is None:
                raise ValueError("empty registry requires explicit unbound server presentation")
            self._shared = shared
        origin = self._shared.public_origin
        assert origin is not None
        self._reserved = {
            *(endpoint(account.storage_url) for account in static_accounts),
            endpoint(origin),
            *static_digests,
        }
        self._subjects = {
            binding.subject for account in static_accounts for binding in account.bindings
        }
        self._store = PrivateSettingsFile(
            bindings / ".registry", _FILE_LIMIT, UNAVAILABLE, trusted_parents=True
        )
        mounts = _mounts()
        self._binding_root_id = _coordinates(bindings, mounts, private=True)[0].identity
        self._resource_root_id = _coordinates(resources, mounts, private=True)[0].identity
        self._lock = Lock()
        self._observed: frozenset[bytes] = frozenset()
        # Reserve admitted assignments, even if a previously used descriptor is
        # withdrawn. They are immutable for this process; never switch an app or
        # in-flight request to newly supplied resources for the same subject.
        self._claimed: dict[str, DynamicBinding] = {}
        self._retired: set[str] = set()  # only names and credential hashes outlive confirmed purge

    def _decode(self, subject: str, raw: bytes, deny: set[bytes]) -> DynamicBinding | None:
        try:
            data = decode_json_object(raw, max_bytes=_FILE_LIMIT)
            account = data.get("account")
            if not isinstance(account, dict):
                return None
            bindings = account.get("bindings")
            # Even an unusable descriptor can contain internal credentials. Do
            # not wait for readiness, a request from the owner, or app creation.
            if isinstance(bindings, list):
                for item in bindings:
                    if isinstance(item, dict):
                        for key in ("token", "storage_token"):
                            value = item.get(key)
                            if isinstance(value, str) and _TOKEN.fullmatch(value):
                                deny.add(_digest(value))
            for key in ("location_upload_storage_token", "dialogue_upload_storage_token"):
                scoped = account.get(key)
                if isinstance(scoped, str) and _TOKEN.fullmatch(scoped):
                    deny.add(_digest(scoped))
            if subject in self._subjects or account.keys() - _ACCOUNT_FIELDS:
                return None
            document = _Document.model_validate(
                {**data, "account": {"static_dir": self._shared.static_dir, **account}}
            )
            lane = document.account
            if (
                lane.public_origin != self._shared.public_origin
                or lane.static_dir != self._shared.static_dir
                or len(lane.bindings) != 1
                or lane.recording_intake_root is None
            ):
                return None
            if document.version == 2:
                root = self._resources / subject
                if (
                    not self._portable
                    or document.claim is None
                    or lane.recording_intake_root != root / "spool"
                    or lane.recording_intake_owner != subject
                    or document.model_profile_file != root / "model-profile/profile.json"
                ):
                    return None
            elif "claim" in data:
                return None
            binding = lane.bindings[0]
            if binding.subject != subject or binding.role != "user" or binding.token is None:
                return None
            return DynamicBinding(
                document,
                endpoint(lane.storage_url),
                frozenset(
                    _digest(t.get_secret_value()) for t in (binding.token, binding.storage_token)
                ),
                hashlib.sha256(raw).hexdigest(),
            )
        except (httpx.InvalidURL, OSError, RuntimeError, ValueError, TypeError, OverflowError):
            return None

    def view(self) -> BindingView:
        """Read each size-bounded descriptor under the publication lock; never truncate the set."""
        lanes: dict[str, DynamicBinding] = {}
        observed: set[bytes] = set()
        with self._lock:
            missing = set(self._claimed)
            with self._store.locked(write=False) as directory:
                try:
                    mounts = _mounts()
                    _require_no_nested_mounts(self._bindings, mounts)
                    info = os.fstat(directory)
                    if (info.st_dev, info.st_ino, _mount_id(directory)) != self._binding_root_id:
                        raise ValueError("binding root changed")
                    with os.scandir(directory) as entries:
                        for entry in entries:
                            match = _FILE_NAME.fullmatch(entry.name)
                            if match is None:
                                if not _TEMP_NAME.fullmatch(entry.name):
                                    raise ValueError("unexpected runtime directory entry")
                                continue
                            missing.discard(match[1])  # present but invalid is not withdrawn
                            info = entry.stat(follow_symlinks=False)
                            if not _private_file(info) or info.st_size > _FILE_LIMIT:
                                # An unsafe file is not a binding. Previously
                                # observed credentials remain denied.
                                continue
                            file = PrivateSettingsFile(
                                self._bindings / entry.name, _FILE_LIMIT, UNAVAILABLE
                            )
                            raw = file.read(directory)
                            if raw is None:
                                # The complete set must be readable under the
                                # lock; never silently drop a protected file on I/O failure.
                                raise ValueError("registry changed during read")
                            if lane := self._decode(match[1], raw, observed):
                                lanes[match[1]] = lane
                except (OSError, RuntimeError, ValueError):
                    raise GatewayError(503, UNAVAILABLE) from None
            self._observed = self._observed | observed
            occurrences = Counter(key for lane in lanes.values() for key in lane.keys)
            claimed = {key: subject for subject, lane in self._claimed.items() for key in lane.keys}
            eligible = {
                subject: lane
                for subject, lane in lanes.items()
                if subject not in self._retired
                and self._claimed.get(subject, lane) == lane
                and all(
                    key not in self._reserved
                    and occurrences[key] == 1
                    and claimed.get(key, subject) == subject
                    for key in lane.keys
                )
            }
            return BindingView(eligible, frozenset(missing))

    def retire_purged(self, physical: str) -> None:
        """Only _RuntimeApps, after matching durable completion. Release the listener, not keys."""
        with self._lock:
            previous = self._claimed.pop(physical)
            self._retired.add(physical)
            self._reserved.update(previous.digests)
            # _observed is deliberately untouched: old private keys still cannot log in.

    def denied(self, credential: SecretStr) -> bool:
        digest = _digest(credential.get_secret_value())
        # Snapshot is immutable and only grows until the ASGI app shuts down.
        return any(hmac.compare_digest(digest, expected) for expected in self._observed)

    def close(self) -> None:
        with self._lock:
            self._observed = frozenset()
            self._claimed.clear()

    def validate_resources(
        self, subject: str, lane: DynamicBinding, *, cold: bool
    ) -> tuple[_Identity, ...]:
        """Read-only. Only an explicitly deferred portable lane may omit a queue."""
        spool = lane.document.account.recording_intake_root
        assert spool is not None
        profile = lane.document.model_profile_file
        root = self._resources / subject
        try:
            if any(
                not path.is_relative_to(root) or path == root for path in (spool, profile.parent)
            ):
                raise ValueError("resources must be under their subject directory")
            mounts = _mounts()
            _require_no_nested_mounts(self._resources, mounts)
            if _coordinates(self._resources, mounts, private=True)[0].identity != (
                self._resource_root_id
            ):
                raise ValueError("resource root changed")
            # With nested mounts forbidden, no links below this separate root
            # can make different subjects' private resource directories alias.
            require_disjoint_settings((spool,), None, (profile.parent,), ())
            require_disjoint_settings((spool,), None, (), (profile,))
            _check_file(profile, optional=True)
            extra: tuple[_Identity, ...] = ()
            if lane.document.version == 2:
                marker = PrivateSettingsFile(root / "intake.json", 512, UNAVAILABLE)
                with marker.locked(write=False) as fd:
                    raw = marker.read(fd)
                    info = _check_file(marker.path)
                    if raw is None or info is None:
                        raise ValueError("missing portable receipt")
                    row = decode_json_object(raw, max_bytes=512)
                    if (
                        row.keys() != {"version", "claim", "provisioned"}
                        or type(row["version"]) is not int
                        or row["version"] != 2
                        or row["claim"] != lane.document.claim
                        or type(row["provisioned"]) is not bool
                    ):
                        raise ValueError("invalid portable receipt")
                    extra = ((info.st_dev, info.st_ino, _mount_id(fd)),)
                    if not row["provisioned"]:
                        if builtins.provider("recording_upload") is not None:
                            raise ValueError("awaiting trusted module setup")
                        if _check_file(spool, optional=True) is not None:
                            raise ValueError("unexpected deferred resource")
                        return (
                            _coordinates(root, mounts, private=True)[0].identity,
                            _coordinates(profile.parent, mounts, private=True)[0].identity,
                            *extra,
                        )
            identities = tuple(
                _coordinates(path, mounts, private=True)[0].identity
                for path in (root, spool, spool / "blobs", profile.parent)
            )
            db_path = spool / _SPOOL_DATABASE
            db = _check_file(db_path)
            assert db is not None
            if cold:
                # RecordingIntake can initialize a new DB at construction.
                # Dynamic assembly must not do host provisioning on demand.
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                    if conn.execute("PRAGMA user_version").fetchone() not in {(2,), (3,)}:
                        raise ValueError("recording spool is not initialized")
            # The queue DB is fixed; the profile itself is intentionally replaced.
            return (*identities, (db.st_dev, db.st_ino, identities[1][2]), *extra)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            raise GatewayError(503, UNAVAILABLE) from None

    def claim(self, subject: str, lane: DynamicBinding) -> None:
        with self._lock:
            if subject in self._retired or any(key in self._reserved for key in lane.keys):
                raise GatewayError(503, UNAVAILABLE)
            previous = self._claimed.get(subject)
            if previous is not None:
                if previous != lane:
                    raise GatewayError(503, UNAVAILABLE)
                return
            if any(key in other.keys for other in self._claimed.values() for key in lane.keys):
                raise GatewayError(503, UNAVAILABLE)
            self._claimed[subject] = lane
