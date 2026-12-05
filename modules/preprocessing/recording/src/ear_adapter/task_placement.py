"""Bind a task to the fixed offline shim; never derive paths/commands from preferences."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path


class PlacementUnavailable(ValueError):
    pass


def bind_placement(frame: bytes, values: Mapping[str, object], revisions: tuple[int, int]) -> bytes:
    config = json.loads(frame)
    keys = ("moss_device", "ecapa_device", "panns_device")
    if set(values) != set(keys) or not all(values[k] in ("cpu", "cuda") for k in keys):
        raise PlacementUnavailable("invalid recording device settings")
    selection = "-".join(str(values[k]) for k in keys)
    argv = config["launcher_argv"]
    if selection not in {"cpu-cpu-cpu", "cuda-cpu-cpu"}:
        raise PlacementUnavailable("recording device combination is not provisioned")
    if argv == ["/opt/ear-c32/offline/recognize"]:
        shim = argv[0]
    elif len(argv) == 2 and Path(argv[0]).is_absolute() and argv[1] == "--ear-task-settings":
        # Explicit opt-in for other host-installed shims; filename alone grants nothing.
        shim = argv[0]
    else:
        # Keep existing custom hosts usable at their original default only. Do
        # not attest to the placement of a third-party executable.
        if selection != "cuda-cpu-cpu":
            raise PlacementUnavailable("legacy recording host does not accept device settings")
        return frame
    config["launcher_argv"] = [shim, "--ear-placement", selection]
    # Persist provenance through the existing published adapter version. Never
    # report an effective revision simply because we prepared this frame.
    config["adapter_version"] += f".g{revisions[0]}.a{revisions[1]}.{selection}"
    return json.dumps(config, separators=(",", ":")).encode() + b"\n"
