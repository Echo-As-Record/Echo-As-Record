"""Bind a task to the fixed offline shim; never derive paths/commands from preferences."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from ear_recording_contracts.native_audio import RecordingPhase

PHASES: tuple[RecordingPhase, ...] = ("speech", "ambient")
_STAGE_OPTIONS = {f"{phase}_{option}" for phase in PHASES for option in ("enabled", "auto_process")}


class PlacementUnavailable(ValueError):
    pass


class ProcessingPaused(PlacementUnavailable):
    """The system accepts uploads but has suspended new worker claims."""


def processor_phases(
    values: Mapping[str, object], *, automatic: bool = False
) -> tuple[RecordingPhase, ...]:
    """Freeze enabled at intake; additionally apply live claim switches at execution."""
    if any(type(values.get(key, True)) is not bool for key in _STAGE_OPTIONS):
        raise PlacementUnavailable("invalid recording processor settings")
    return tuple(
        phase
        for phase in PHASES
        if values.get(f"{phase}_enabled", True)
        and (not automatic or values.get(f"{phase}_auto_process", True))
    )


def bind_placement(frame: bytes, values: Mapping[str, object], revisions: tuple[int, int]) -> bytes:
    config = json.loads(frame)
    keys = ("moss_device", "ecapa_device", "panns_device")
    # Only devices are mandatory in old snapshots. Internal processing options
    # never alter the argv or serialized configuration of external shims.
    processor_phases(values)
    options = {
        *_STAGE_OPTIONS,
        "auto_process",
        "resident",
        "split_threshold",
        "dynamic_tokens",
        "tokens_per_second",
        "max_new_tokens",
    }
    if values.keys() - {*keys, *options} or not all(values.get(k) in ("cpu", "cuda") for k in keys):
        raise PlacementUnavailable("invalid recording device settings")
    threshold = values.get("split_threshold", 1.0)
    rate = values.get("tokens_per_second", 32)
    limit = values.get("max_new_tokens", 2048)
    if (
        type(values.get("auto_process", True)) is not bool
        or type(values.get("resident", True)) is not bool
        or type(values.get("dynamic_tokens", True)) is not bool
        or type(rate) is not int
        or not 8 <= rate <= 128
        or type(limit) is not int
        or not 128 <= limit <= 2048
        or not (type(threshold) is int or type(threshold) is float)
        or not 1 <= threshold <= 30
    ):
        raise PlacementUnavailable("invalid recording processing settings")
    if values.get("auto_process", True) is False:
        raise ProcessingPaused("automatic recording processing paused")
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
