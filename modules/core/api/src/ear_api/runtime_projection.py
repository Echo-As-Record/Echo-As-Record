"""Trusted Linux host seam, deliberately not wired to HTTP or any supervisor.

Provision a stable owner-private 0700 directory named for the bound ordinary
subject, with 0600 ``runtime.json`` and an existing 0700 ``worker-policy/``:

    {"subject":"lane-a","policy_root":"/private/account-module-settings"}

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
"""

from __future__ import annotations

import argparse
import json
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field

from ear_api.account_module_controls import AccountModuleControls, PolicySnapshot
from ear_api.interaction_paths import require_disjoint_settings, require_private_settings_root
from ear_api.models import load_json_object
from ear_api.module_manifests import InstalledCatalog, discover_installed_modules
from ear_api.private_settings import PrivateSettingsFile
from ear_api.upstream import GatewayError

Status = Literal["projected", "unavailable"]
_CONFIG = "runtime.json"
_TARGET = "worker-policy"
_STATE = "module-center-state.json"
_LIMIT = 16384
_CODE = "runtime_projection_unavailable"
_UNAVAILABLE = (OSError, ValueError, RuntimeError, GatewayError)
_NATIVE = ("recording_upload", "location_upload")


class _Spec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    policy_root: str


def _v3(snapshot: PolicySnapshot | None, installed: InstalledCatalog) -> bytes:
    def policy(module: str) -> tuple[bool, int]:
        if snapshot is None or module not in installed or installed[module].external:
            return False, 1
        # These are the lane's saved revisions, not effective revision counters.
        # A global ceiling change can flip the bit without changing this revision.
        return snapshot.enabled(module), snapshot.saved(module).revision

    state: dict[str, object] = {
        "version": 3,
        "results_enabled": True,  # Retired compatibility field, not a policy.
        "results_revision": 1,
        # Required by the v3 wire format, never project a retired grant.
        "legacy_ear_enabled": False,
        "legacy_ear_revision": 1,
        "librechat": {"enabled": False, "revision": 1, "trigger": "idle"},
    }
    for module in _NATIVE:
        state[f"{module}_enabled"], state[f"{module}_revision"] = policy(module)
    return json.dumps(state, separators=(",", ":")).encode() + b"\n"


@dataclass(frozen=True, slots=True, repr=False)
class RuntimeLane:
    """One host-owned account binding. Load only the deployer's protected lane spec."""

    _root: Path
    _policy_root: Path
    _subject: str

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
        config = load_json_object(raw, max_bytes=_LIMIT, authority=False)
        config.pop("collector_commands", None)  # Inert in older lane descriptors.
        spec = _Spec.model_validate(config)
        if root.name != spec.subject:
            raise ValueError("lane config does not match its directory")
        policy_root = Path(spec.policy_root)
        if policy_root.anchor != "/" or not policy_root.name or ".." in policy_root.parts:
            raise ValueError("policy root must be absolute and canonical")
        return cls(root, policy_root, spec.subject)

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
