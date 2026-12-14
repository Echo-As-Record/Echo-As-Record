"""Release-only local provider. No user paths, network, listeners or model imports here."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION
from ear_recording_contracts.native_audio import RecordingPhase

from ear_adapter.task_placement import processor_phases

# Process-local and keyed by the trusted spool, never by a caller-supplied account.
_health: dict[Path, tuple[float, str, str]] = {}


def report(root: Path, state: str, device: str = "") -> None:
    _health[root] = (time.monotonic(), state, device)


def health(root: Path) -> dict[str, str] | None:
    data = _health.get(root)
    if data is None:
        return None
    at, state, device = data
    if time.monotonic() - at > (310 if state == "starting" else 10):
        return {"state": "waiting", "device": device}
    return {"state": state, "device": device}


class Bundle(dict):
    """Only bind_release constructs this from the trusted release, not a JSON option."""

    def __init__(self, root: Path, options: dict):
        if (
            set(options) - {"npu"} != {"sha256", "cuda"}
            or type(options["cuda"]) is not bool
            or ("npu" in options and (options["npu"] is not True or options["cuda"]))
            or not isinstance(options["sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", options["sha256"])
        ):
            raise ValueError("invalid bundled recording profile")
        self.root = root
        self.digest = options["sha256"]
        self.cuda = options["cuda"]
        self.npu = options.get("npu", False)
        tools = root / "isolated"
        super().__init__(
            offline_isolated=True,
            adapter_version=f"{NATIVE_ADAPTER_VERSION}+local-{self.digest}",
            launcher_argv=[str(tools / "recognize"), "--ear-task-settings"],
            ffmpeg_path=str(tools / "ffmpeg"),
            ffprobe_path=str(tools / "ffprobe"),
        )
        self.retry: dict[tuple[str, RecordingPhase], float] = {}

    def prepare(self, spool: Path, scratch: Path, preferences: dict) -> dict:
        device = preferences["moss_device"]
        # The existing default is a preference for the release accelerator.
        # Only the sealed Ascend release can select NPU; never probe its device
        # from the web process or silently substitute CPU after a failed check.
        if device == "cuda":
            if self.npu:
                device = "npu"
            elif not (self.cuda and Path("/dev/nvidia0").exists()):
                device = "cpu"
        if device not in ("cpu", "cuda") and not (device == "npu" and self.npu):
            report(spool, "unavailable")
            raise ValueError("invalid device")
        phases = processor_phases(preferences, automatic=True)
        report(spool, "starting", device if "speech" in phases else "cpu")
        try:
            verify(self.root, self.digest)
        except Exception:
            report(spool, "unavailable", device)
            raise
        # Check only authorized phases. An unavailable model must not prevent
        # its sibling from running or turn its own queued tasks into failures.
        effective = {**preferences, "moss_device": device}
        for phase in phases:
            placement = "cpu" if phase == "ambient" else device
            key = (placement, phase)
            if self.retry.get(key, 0) <= time.monotonic():
                try:
                    check(self.root, self.digest, placement, scratch, phase)
                    continue
                except Exception:
                    self.retry[key] = time.monotonic() + 60
            effective[f"{phase}_auto_process"] = False
        if not processor_phases(effective, automatic=True):
            report(spool, "unavailable", device)
            raise RuntimeError("recording provider unavailable")
        return effective


@lru_cache(maxsize=2)
def verify(root: Path, digest: str) -> None:
    """Release trees are immutable until restart. Check the exact closure before first use."""
    raw = (root / "inventory.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("bad recording inventory")
    expected = json.loads(raw)
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        if info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
            raise ValueError("untrusted recording asset")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("special recording asset")
        if path != root / "inventory.json":
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != expected.pop(
                    path.relative_to(root).as_posix(), None
                ):
                    raise ValueError("recording asset mismatch")
    if expected:
        raise ValueError("missing recording asset")


@lru_cache(maxsize=32)
def check(root: Path, digest: str, device: str, scratch: Path, phase: RecordingPhase) -> None:
    """Probe once per installed version/device/lane. Only the successful result is cached."""
    with tempfile.TemporaryDirectory(dir=scratch) as cwd:
        for command in (
            [root / "isolated/ffmpeg", "-version"],
            [root / "isolated/ffprobe", "-version"],
            [root / "isolated/recognize", "--check", device + "-cpu-cpu", "--ear-stage", phase],
        ):
            subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                cwd=cwd,
                env={},
                timeout=300,
                start_new_session=True,
                check=True,
            )
