#!/usr/bin/env python3
"""Trusted Linux host runner. One fair, synchronous ear-native-worker pass per call."""

from __future__ import annotations

import argparse
import json
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import asdict, dataclass
from functools import cache
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit

from ear_adapter.native_worker_cli import (
    _MAX_CONFIG_BYTES,
    _executable,
    _settings_bytes,
)
from ear_adapter.native_worker_cli import (
    Settings as NativeSettings,
)
from ear_adapter.task_placement import PlacementUnavailable, ProcessingPaused, bind_placement
from ear_api.account_module_controls import AccountModuleControls
from ear_api.interaction_paths import require_disjoint_settings, require_private_settings_root
from ear_api.models import load_json_object
from ear_api.module_manifests import discover_installed_modules
from ear_api.private_settings import PrivateSettingsFile
from ear_api.runtime_projection import RuntimeLane
from fair_slot import Binding, FairSlot, Readiness, ReadinessUnknown, SlotBusy, SlotHeld, Snapshot

Admission = Callable[[str], AbstractContextManager[bool]]
ValidateLane = Callable[[str, RuntimeLane, NativeSettings], None]

_UNAVAILABLE = "recording_slot_unavailable"
_STATE = "module-center-state.json"
_SUBJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_AWAITING = b'{"status":"awaiting_admission"}\n'
_REPORT = {"module": "adapter", "event_id": None, "root_feedback_id": "system", "depth": 0}
_OUTCOMES = {
    "published": 0,
    "claimed": 0,
    "idle": 0,
    "disabled": 0,
    "refused": 0,
    "stopped": 0,
    "busy": 1,
    "cutover_required": 1,
    "invalid_config": 2,
    "worker_unavailable": 1,
    "commit_unknown": 1,
}
_AFTER_GRANT = {"published", "claimed", "idle", "refused", "commit_unknown"}
_BEFORE_GRANT = {
    "disabled",
    "refused",
    "stopped",
    "busy",
    "cutover_required",
    "invalid_config",
    "worker_unavailable",
}


@dataclass(frozen=True, slots=True)
class Result:
    status: str
    lane: str | None = None
    token: str | None = None


def _private_json(path: Path, limit: int) -> bytes:
    file = PrivateSettingsFile(path, limit, _UNAVAILABLE, trusted_parents=True)
    with file.locked(write=False) as directory:
        raw = file.read(directory)
    if raw is None:
        raise ValueError("missing private config")
    return raw


def _registry(root: Path) -> tuple[str, ...]:
    config = load_json_object(_private_json(root / "recording-slot.json", 4096), authority=False)
    names = config.get("lanes")
    if (
        config.keys() != {"lanes"}
        or not isinstance(names, list)
        or not names
        or any(
            not isinstance(name, str) or not _SUBJECT.fullmatch(name) or name == "slot"
            for name in names
        )
        or len(set(names)) != len(names)
    ):
        raise ValueError("invalid recording slot registry")
    return tuple(names)


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    with suppress(ValueError):
        host = str(ip_address(host))
    return parsed.scheme, host, parsed.port or (443 if parsed.scheme == "https" else 80)


@dataclass(frozen=True, slots=True, repr=False)
class _Lane:
    directory: Path
    projection: RuntimeLane
    config: bytes

    @property
    def name(self) -> str:
        return self.directory.name

    def refresh(self) -> Readiness:
        if self.projection.project() != "projected":
            return Readiness.UNKNOWN
        policy = self.directory / "worker-policy"
        state = load_json_object(_private_json(policy / _STATE, 4096), authority=False)
        enabled = state.get("recording_upload_enabled")
        if (
            type(state.get("version")) is not int
            or state["version"] != 3
            or type(enabled) is not bool
        ):
            return Readiness.UNKNOWN
        # Eligibility only. The worker will still check its own posture and spool.
        return Readiness.READY if enabled else Readiness.DISABLED


def _load_lanes(
    root: Path, names: tuple[str, ...], validate_lane: ValidateLane | None = None
) -> dict[str, _Lane]:
    lanes = {}
    origins, credentials, sources = set(), set(), set()
    for name in names:
        directory = root / name
        projection = RuntimeLane.load(directory / "runtime.json")
        sources.add(projection._policy_root)
        raw = _private_json(directory / "recording.json", _MAX_CONFIG_BYTES)
        # Normalize to one bounded stdin frame, then validate the exact native config.
        value = load_json_object(raw, max_bytes=_MAX_CONFIG_BYTES, authority=False)
        raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
        if len(raw) > _MAX_CONFIG_BYTES:
            raise ValueError("oversized recording snapshot")
        settings = _settings_bytes(raw)
        if (
            settings.spool_root != directory / "spool"
            or settings.scratch_dir != directory / "scratch"
            or settings.module_state_dir != directory / "worker-policy"
        ):
            raise ValueError("recording paths do not match their lane")
        if validate_lane is not None:
            validate_lane(name, projection, settings)
        origin = _origin(settings.storage_url)
        if origin in origins or settings.storage_token in credentials:
            raise ValueError("recording storage bindings must be distinct")
        origins.add(origin)
        credentials.add(settings.storage_token)
        lanes[name] = _Lane(directory, projection, raw)
    if len(sources) != 1:
        raise ValueError("expected one authoritative module policy root")
    require_disjoint_settings((), None, (root, *sources), ())
    return lanes


def _worker(
    executable: str,
    config: bytes,
    can_claim: Callable[[], AbstractContextManager[bool]],
) -> str:
    # Run the installed console script, not a configurable shell/argv. The config
    # (including the credential) is passed once on a private pipe, never via argv,
    # env, logs, or a second on-disk copy. A separate session shields the worker
    # from the runner's stop signal. Never time out/kill an admitted child here.
    with subprocess.Popen(
        [sys.executable, "-I", "-B", executable, "--scheduled-once"],
        env={},
        cwd="/",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        # No buffered grant can be retried by close() after the fence is released.
        bufsize=0,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as worker:
        assert worker.stdin is not None and worker.stdout is not None
        granted = admission_failed = False
        try:
            frame = memoryview(config)
            while frame:
                written = worker.stdin.write(frame)
                if not written:
                    raise OSError("failed to write native configuration")
                frame = frame[written:]
            worker.stdin.flush()
            raw = worker.stdout.readline(512)
            if raw == _AWAITING:
                try:
                    with can_claim() as allowed:
                        if allowed:
                            # Once attempted, a lost or invalid reply is unknown. The
                            # actual write AND flush belong inside the lifecycle fence.
                            granted = True
                            if worker.stdin.write(b"grant\n") != len(b"grant\n"):
                                raise OSError("failed to write native grant")
                            worker.stdin.flush()
                except Exception:
                    admission_failed = True
                worker.stdin.close()  # EOF denies (also on parent exit before grant).
                raw = worker.stdout.readline(512)
        except OSError:
            raw = b""
        finally:
            worker.stdin.close()
            worker.stdout.close()
        code = worker.wait()
    if admission_failed:
        return "unknown" if granted else "worker_unavailable"
    try:
        report = (
            load_json_object(raw, max_bytes=511, authority=False) if raw.endswith(b"\n") else None
        )
        if isinstance(report, dict) and report.keys() == {*_REPORT, "status"}:
            status = report.pop("status")
            if (
                report == _REPORT
                and type(status) is str
                and _OUTCOMES.get(status) == code
                and status in (_AFTER_GRANT if granted else _BEFORE_GRANT)
            ):
                return status
    except (ValueError, RecursionError):
        pass
    return "unknown" if granted else "worker_unavailable"


def _slot(
    root: Path, bindings: tuple[Binding, ...] = (), *, directory: Path | None = None
) -> FairSlot:
    require_private_settings_root(root)
    if directory is None:
        directory = root / "slot"
    else:
        if directory.parent != root.parent:
            raise ValueError("managed recording slot must be a sibling of the resources root")
        require_disjoint_settings((), None, (root, directory), ())
    require_private_settings_root(directory)
    return FairSlot(directory, bindings)


def dispatch(
    root: Path,
    *,
    stopping: Callable[[], bool] = lambda: False,
    candidates: tuple[str, ...] | None = None,
    slot_directory: Path | None = None,
    admission: Admission | None = None,
    validate_lane: ValidateLane | None = None,
) -> Result:
    """Run at most one native claim; managed candidates and callbacks are host-only."""
    if stopping():
        return Result("stopped")
    require_private_settings_root(root)
    if candidates is None:
        names = _registry(root)
    else:
        if (
            slot_directory is None
            or admission is None
            or any(not isinstance(name, str) or not _SUBJECT.fullmatch(name) for name in candidates)
            or len(set(candidates)) != len(candidates)
        ):
            raise ValueError("invalid managed recording candidates")
        names = candidates
    executable = (
        _executable(str(Path(sys.executable).with_name("ear-native-worker"))) if names else ""
    )

    @cache
    def lanes() -> dict[str, _Lane]:
        # Lazy: configuration loads only under the slot lock and only once per pass.
        return _load_lanes(root, names, validate_lane)

    def eligible(name: str) -> bool:
        if admission is None:
            return True
        with admission(name) as allowed:
            return allowed

    def probe(name: str) -> Snapshot:
        if not eligible(name):
            return Snapshot(Readiness.DISABLED)
        lane = lanes()[name]
        return Snapshot(lane.refresh(), lane.config)

    def admit(name: str) -> bool:
        if stopping():
            return False
        try:
            # Revalidate each projection after native preflight (which can block).
            # Refresh the selected lane last; do not reload its pinned worker config.
            for other, lane in lanes().items():
                if other != name and eligible(other) and lane.refresh() is Readiness.UNKNOWN:
                    return False
            return lanes()[name].refresh() is Readiness.READY and not stopping()
        except Exception:
            return False

    def run(name: str, snap: Snapshot) -> str:
        lane = lanes()[name]
        controls = AccountModuleControls(
            lane.projection._policy_root, name, discover_installed_modules()
        )
        task = controls.bind_for_task("recording_upload")()
        if task is None:
            return "disabled"
        try:
            frame = bind_placement(
                snap.config,
                task.global_settings.values,
                (task.global_settings.revision, task.account_settings.revision),
            )
        except ProcessingPaused:
            return "disabled"
        except PlacementUnavailable:
            return "invalid_config"
        return _worker(executable, frame, lambda: grant(name))

    def bind(name: str) -> Binding:
        return Binding(
            name,
            lambda: probe(name),
            lambda snap: run(name, snap),
        )

    @contextmanager
    def grant(name: str) -> Iterator[bool]:
        # Projection can involve filesystem work. Do it before taking the short
        # lifecycle lock; recheck stop and lifecycle with the child at the gate.
        if not admit(name):
            yield False
            return
        with admission(name) if admission is not None else nullcontext(True) as allowed:
            yield allowed and not stopping()

    slot = _slot(root, tuple(map(bind, names)), directory=slot_directory)
    try:
        with slot.acquire(freeze_on_unknown=True) as lease:
            if stopping():
                return Result("stopped")
            if lease is None:
                return Result("no_enabled_lane")
            claim = lease.claim
            try:
                status = lease.run()
            except Exception:
                status = "unknown"
            if not isinstance(status, str) or status in {"unknown", "commit_unknown"}:
                lease.hold()
                return Result(
                    status if isinstance(status, str) else "unknown", claim.lane, claim.token
                )
            return Result(status, claim.lane)
    except SlotBusy:
        return Result("slot_busy")
    except SlotHeld as held:
        return Result("slot_held", held.claim.lane, held.claim.token)
    except ReadinessUnknown as failed:
        return Result("refresh_unavailable", failed.lane)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--init", action="store_true")
    action.add_argument("--once", action="store_true")
    action.add_argument("--pending", action="store_true")
    action.add_argument("--resolve", metavar="RECONCILED_TOKEN")
    args = parser.parse_args(argv)
    stopped = False

    def request_stop(*_: object) -> None:
        nonlocal stopped
        stopped = True

    try:
        if sys.platform != "linux":
            raise ValueError
        if args.once:
            term = signal.signal(signal.SIGTERM, request_stop)
            interrupt = signal.signal(signal.SIGINT, request_stop)
            try:
                result = dispatch(args.root, stopping=lambda: stopped)
            finally:
                signal.signal(signal.SIGINT, interrupt)
                signal.signal(signal.SIGTERM, term)
        else:
            slot = _slot(args.root)
            if args.init:
                slot.initialize()
                result = Result("initialized")
            elif args.pending:
                claim = slot.pending()
                result = (
                    Result("clear")
                    if claim is None
                    else Result("slot_held", claim.lane, claim.token)
                )
            else:
                slot.resolve(args.resolve)
                result = Result("resolved")
    except SlotBusy:
        result = Result("slot_busy")
    except Exception:
        result = Result("unavailable")
    print(json.dumps({k: v for k, v in asdict(result).items() if v is not None}))
    return (
        0
        if result.status
        in {
            "initialized",
            "clear",
            "resolved",
            "published",
            "claimed",
            "idle",
            "disabled",
            "stopped",
            "no_enabled_lane",
        }
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
