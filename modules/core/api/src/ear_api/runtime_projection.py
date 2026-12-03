"""Trusted Linux host seam, deliberately not wired to HTTP or any supervisor.

Provision a stable owner-private 0700 directory named for the bound ordinary
subject, with 0600 ``runtime.json`` and an existing 0700 ``worker-policy/``:

    {"subject":"lane-a","policy_root":"/private/account-module-settings",
     "collector_commands":{"legacy_ear":["/trusted/bin/legacy-once"]}}

The shared authoritative root stays host-only. Mount only worker-policy (the
**directory**, read-only, with matching UID visibility) as the native CLI's
``module_state_dir``. Do not share/reassign lane directories, allow worker writes,
or configure a broker in the target. Keep the spec, roots and mounts stable
while in use. Do not use this as admission or readiness.

Run ``python -m ear_api.runtime_projection --config /.../lane-a/runtime.json``
before enabling dispatch. An optional supervisor can periodically repeat it;
a file cannot expire or follow source updates by itself. Gate dispatch on refresh
success and stop admitting work if refresh fails, including if the target cannot
be updated. There is no readiness latch, scheduling, or in-flight cancellation.

Collector bindings call only a trusted synchronous executor with fixed argv.
The host needs write access to the settings root for per-account/module lock
files; these are not policy files and must not be removed while in use.
The executor must run the stock oneshot in its isolated lane and hold the call
until it exits (no shell, background jobs, or host mounts/env inherited by the
worker). Only the fixed module argv crosses this seam, not policy roots,
settings values, or account selectors. No process management is provided.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ear_api.account_module_controls import AccountModuleControls, PolicySnapshot
from ear_api.interaction_paths import (
    _directory,
    _private,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

Collector = Literal["legacy_ear", "collect_librechat"]
Status = Literal["projected", "unavailable"]
_CONFIG = "runtime.json"
_TARGET = "worker-policy"
_STATE = "module-center-state.json"
_LIMIT = 16384
_CODE = "runtime_projection_unavailable"
_UNAVAILABLE = (OSError, ValueError, RuntimeError, GatewayError)
_NATIVE = ("legacy_ear", "recording_upload", "location_upload")
_COLLECTORS = {"legacy_ear", "collect_librechat"}


class _Spec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    policy_root: str
    collector_commands: dict[Collector, list[str]] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def fixed_commands(self) -> Self:
        for argv in self.collector_commands.values():
            if (
                not 1 <= len(argv) <= 32
                or not Path(argv[0]).is_absolute()
                or any(len(arg) > 4096 or "\0" in arg for arg in argv)
            ):
                raise ValueError("invalid trusted collector argv")
        return self


def _v3(snapshot: PolicySnapshot | None, installed: InstalledCatalog) -> bytes:
    def policy(module: str) -> tuple[bool, int]:
        if snapshot is None or module not in installed or installed[module].external:
            return False, 1
        # These are the lane's saved revisions, not effective revision counters.
        # A global ceiling change can flip the bit without changing this revision.
        return snapshot.enabled(module), snapshot.saved(module).revision

    enabled, revision = policy("librechat")  # Preprocessing, not collect_librechat.
    state: dict[str, object] = {
        "version": 3,
        "results_enabled": True,  # Retired compatibility field, not a policy.
        "results_revision": 1,
        "librechat": {"enabled": enabled, "revision": revision, "trigger": "idle"},
    }
    for module in _NATIVE:
        state[f"{module}_enabled"], state[f"{module}_revision"] = policy(module)
    return json.dumps(state, separators=(",", ":")).encode() + b"\n"


@dataclass(frozen=True, slots=True)
class Invocation:
    status: Literal["ran", "disabled", "busy", "unavailable"]
    returncode: int | None = None


@contextmanager
def _collector_lock(root: Path, subject: str, module: Collector) -> Iterator[bool]:
    # Independent of the API's directory flock: an in-flight run must not block
    # policy writes or another lane/module. Never unlink/recreate a lock inode.
    with _directory(root, trusted_parents=True) as directory:
        if not _private(os.fstat(directory)):
            raise ValueError("unsafe policy root")
        fd = os.open(
            f".runtime-{subject}-{module}.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
            dir_fd=directory,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
            ):
                raise ValueError("unsafe runtime lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeLane:
    """One host-owned account binding. Load only the deployer's protected lane spec."""

    _root: Path
    _policy_root: Path
    _subject: str
    _commands: tuple[tuple[Collector, tuple[str, ...]], ...]

    @classmethod
    def load(cls, path: Path) -> Self:
        root = path.parent
        if path.name != _CONFIG:
            raise ValueError("invalid lane config name")
        require_private_settings_root(root)
        spec_file = PrivateSettingsFile(path, _LIMIT, _CODE, trusted_parents=True)
        with spec_file.locked(write=False) as directory:
            raw = spec_file.read(directory)
        if raw is None:
            raise ValueError("missing lane config")
        spec = _Spec.model_validate(load_json_object(raw, max_bytes=_LIMIT, authority=False))
        if root.name != spec.subject:
            raise ValueError("lane config does not match its directory")
        policy_root = Path(spec.policy_root)
        if policy_root.anchor != "/" or not policy_root.name or ".." in policy_root.parts:
            raise ValueError("policy root must be absolute and canonical")
        return cls(
            root,
            policy_root,
            spec.subject,
            tuple((module, tuple(argv)) for module, argv in spec.collector_commands.items()),
        )

    def _source_ready(self) -> bool:
        if self._root.is_relative_to(self._policy_root) or self._policy_root.is_relative_to(
            self._root
        ):
            raise ValueError("source and lane paths must be disjoint")
        try:
            require_private_settings_root(self._policy_root)
        except _UNAVAILABLE:
            return False
        # Check bind-mount aliases as well as ordinary paths. Never publish into
        # a directory known to overlap the authoritative settings tree.
        require_disjoint_settings((), None, (self._policy_root, self._root), ())
        return True

    def project(self, *, catalog: InstalledCatalog | None = None) -> Status:
        """Refresh one v3 file; source failure publishes all operative bits off."""
        require_private_settings_root(self._root)
        state_file = PrivateSettingsFile(
            self._root / _TARGET / _STATE, 4096, _CODE, trusted_parents=True
        )
        with state_file.locked(write=True) as directory:
            # Serialize the read and publish for this lane, not merely the rename.
            payload = _v3(None, {})
            status: Status = "unavailable"
            if self._source_ready():
                try:
                    installed = discover_installed_modules() if catalog is None else catalog
                    controls = AccountModuleControls(self._policy_root, self._subject, installed)
                    payload = _v3(controls.snapshot(), installed)
                    status = "projected"
                except _UNAVAILABLE:
                    pass  # Publish the stopped state and report the refresh failure.
            try:
                state_file.write(directory, payload)
            except OSError:
                # If a durable replacement failed, try to withdraw any readable
                # old/new latch. An absent native policy raises rather than defaults on.
                with suppress(OSError):
                    os.unlink(_STATE, dir_fd=directory)
                    os.fsync(directory)
                raise
        return status

    def bind_collector(
        self,
        module: Collector,
        execute: Callable[[tuple[str, ...]], int],
        *,
        catalog: InstalledCatalog | None = None,
    ) -> Callable[[], Invocation]:
        """Bind a configured stock collector to trusted execution; takes no run inputs."""
        commands = dict(self._commands)
        if module not in _COLLECTORS or module not in commands:
            raise ValueError("collector not configured for this lane")
        argv = commands[module]
        installed = discover_installed_modules() if catalog is None else catalog
        controls = AccountModuleControls(self._policy_root, self._subject, installed)
        read = controls.bind_for_task(module)

        def invoke() -> Invocation:
            with ExitStack() as stack:
                try:
                    require_private_settings_root(self._root)
                    if not self._source_ready():
                        return Invocation("unavailable")
                    if not stack.enter_context(
                        _collector_lock(self._policy_root, self._subject, module)
                    ):
                        return Invocation("busy")
                    if read() is None:
                        return Invocation("disabled")
                except _UNAVAILABLE:
                    return Invocation("unavailable")
                # From here on it is in flight. Later policy changes don't cancel it.
                return Invocation("ran", execute(argv))

        return invoke


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ear_api.runtime_projection", allow_abbrev=False
    )
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        status = RuntimeLane.load(args.config).project()
    except _UNAVAILABLE:
        status = "unavailable"
    print(json.dumps({"status": status}))
    return 0 if status == "projected" else 1


if __name__ == "__main__":
    raise SystemExit(main())
