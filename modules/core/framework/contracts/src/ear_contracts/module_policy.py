"""Read-only policy projection from the local, trusted module broker's bind directory."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Literal

PolicyId = Literal["legacy_ear", "recording_upload", "location_upload"]


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate module policy property")
    return result


def policy_enabled(directory: Path, module: PolicyId) -> bool:
    """Read current policy or its historical default; raise on missing/unsafe state."""
    if module not in ("legacy_ear", "recording_upload", "location_upload"):
        raise ValueError("unknown module policy")
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("absolute module state directory required")
    p = directory / "module-center-state.json"
    descriptor = os.open(p, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise ValueError("unsafe module state file")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("oversize module state file")
    state = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(state, dict):
        raise ValueError("bad module state")
    version = state.get("version")
    if type(version) is not int or version not in (1, 2, 3):
        raise ValueError("bad module state version")
    if version == 1:
        # Keep accepting v1 files: the retired results bit is only part of
        # their historical shape, not an operative policy.
        if state.keys() != {"version", "librechat", "results_enabled", "results_revision"} or (
            type(state.get("results_enabled")) is not bool
        ):
            raise ValueError("bad module state")
        if module in ("legacy_ear", "recording_upload"):
            return True
    if module == "location_upload":
        if version < 3:
            return False
        revision = state.get("location_upload_revision")
        if type(revision) is not int or not 1 <= revision <= 2**53 - 1:
            raise ValueError("bad location policy revision")
    enabled = state.get(f"{module}_enabled")
    if type(enabled) is not bool:
        raise ValueError("bad module state")
    return enabled
