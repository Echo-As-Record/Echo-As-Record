"""Trusted, single-lane recording gate. Not an API endpoint or a scheduler."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from ear_adapter.native_worker_cli import _MAX_CONFIG_BYTES, _enabled, _executable, _settings_bytes
from ear_adapter.task_placement import PlacementUnavailable, ProcessingPaused, bind_placement
from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls
from ear_api.interaction_paths import require_disjoint_settings, require_private_settings_root
from ear_api.models import load_json_object
from ear_api.module_manifests import discover_installed_modules
from ear_api.private_settings import PrivateSettingsFile
from ear_api.runtime_projection import _v3
from fair_slot import Readiness
from recording_slot import _OUTCOMES, _worker

_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_NOT_READY = "mapped_recording_unavailable"
_ROOT = Path("/ear-c32")
_RO = ("directory", "policy", "config")
_RW = ("spool", "scratch", "worker-policy")
_GATE = b'{"status":"at_gate"}\n'
_CONTINUE = b"continue\n"  # Host may veto; only the local gate can grant.


def run_lane(
    root: Path, subject: str, *, permit: Callable[[], bool], stopping: Callable[[], bool]
) -> str:
    """Run synchronously under the caller's durable FairSlot lease, never detached.

    `root` and `subject` come only from the trusted launcher. Its protected
    config fixes the Storage credential/origin and the offline executables.
    """
    if not _SUBJECT.fullmatch(subject):
        raise ValueError(_NOT_READY)
    roots = tuple(root / name for name in (*_RO, *_RW))
    for path in roots:
        require_private_settings_root(path)
    require_disjoint_settings((), None, roots, ())
    directory = AccountDirectory(root / "directory/accounts.json")
    config = PrivateSettingsFile(
        root / "config/recording.json", _MAX_CONFIG_BYTES, _NOT_READY, trusted_parents=True
    )
    with config.locked(write=False) as fd:
        original = config.read(fd)
    if original is None:
        raise ValueError(_NOT_READY)
    data = load_json_object(original, max_bytes=_MAX_CONFIG_BYTES, authority=False)
    frame = json.dumps(data, separators=(",", ":")).encode() + b"\n"
    if len(frame) > _MAX_CONFIG_BYTES:
        raise ValueError(_NOT_READY)
    settings = _settings_bytes(frame)
    if (settings.spool_root, settings.scratch_dir, settings.module_state_dir) != roots[3:]:
        raise ValueError(_NOT_READY)
    catalog = discover_installed_modules()
    controls = AccountModuleControls(root / "policy", subject, catalog)
    target = PrivateSettingsFile(
        root / "worker-policy/module-center-state.json", 4096, _NOT_READY, trusted_parents=True
    )

    def refresh() -> Readiness:
        # Use the stock v3 format and projection lock order; no stale "on" latch
        # can grant a run if the fresh source read or durable projection failed.
        with target.locked(write=True) as fd:
            policy = controls.snapshot()
            target.write(fd, _v3(policy, catalog))
            return Readiness.READY if _enabled(settings) else Readiness.DISABLED

    if stopping():
        return "stopped"
    if refresh() is not Readiness.READY:
        return "disabled"

    @contextmanager
    def grant() -> Iterator[bool]:
        # Called only after stock Storage identity/offline preflight. Neither the
        # host handshake nor policy I/O may run under the lifecycle lock.
        if stopping() or not permit() or stopping() or refresh() is not Readiness.READY:
            yield False
            return
        with directory.runtime_admission(subject) as allowed:
            # _worker writes AND flushes the literal grant to the local worker
            # pipe here. Neither a lifecycle snapshot nor a remote ack can do it.
            yield allowed and not stopping()

    executable = _executable(str(Path(sys.executable).with_name("ear-native-worker")))
    task = controls.bind_for_task("recording_upload")()
    if task is None:
        return "disabled"
    try:
        frame = bind_placement(
            frame,
            task.global_settings.values,
            (task.global_settings.revision, task.account_settings.revision),
        )
    except ProcessingPaused:
        return "disabled"
    except PlacementUnavailable:
        return "invalid_config"
    return _worker(executable, frame, grant)


def call_lane(launcher: Sequence[str], *, permit: Callable[[], bool]) -> str:
    """Host side: use a prebound, trusted launcher, inside the durable slot lease.

    No deadline/kill after permission may have reached the process. A lost or
    malformed exchange is always unknown, even if the local CLI already exited.
    """
    if isinstance(launcher, str | bytes) or not launcher or not Path(launcher[0]).is_absolute():
        raise ValueError(_NOT_READY)
    try:
        with subprocess.Popen(
            launcher,
            cwd="/",
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        ) as child:
            assert child.stdin is not None and child.stdout is not None
            continued = False
            try:
                raw = child.stdout.readline(128)
                if raw == _GATE:
                    if permit():
                        continued = True
                        if child.stdin.write(_CONTINUE) != len(_CONTINUE):
                            raise OSError(_NOT_READY)
                        child.stdin.flush()
                    child.stdin.close()  # EOF is a veto, also if the parent dies at the gate.
                    raw = child.stdout.readline(128)
                child.stdin.close()
                extra = child.stdout.read(1) if raw.endswith(b"\n") else b"invalid"
            finally:
                child.stdin.close()
                child.stdout.close()
            code = child.wait()
        if not extra:
            for status, expected in _OUTCOMES.items():
                if (
                    code == expected
                    and raw == b'{"status":"' + status.encode("ascii") + b'"}\n'
                    and (continued or status not in {"idle", "published", "claimed"})
                ):
                    return status
    except Exception:
        pass
    return "unknown"


def _posture(root: Path) -> None:
    if os.getresuid() != (10001,) * 3 or os.getresgid() != (10001,) * 3:
        raise ValueError(_NOT_READY)
    if set(os.getgroups()) - {10001}:
        raise ValueError(_NOT_READY)
    with open("/proc/self/status") as info:
        fields = dict(line.rstrip().split(":", 1) for line in info)
    if fields["NoNewPrivs"].strip() != "1" or any(
        int(fields[key], 16) for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
    ):
        raise ValueError(_NOT_READY)
    for name in (*_RO, *_RW):
        if bool(os.statvfs(root / name).f_flag & os.ST_RDONLY) != (name in _RO):
            raise ValueError(_NOT_READY)


def _permit() -> bool:
    fd = sys.stdin.fileno()
    # One short frame on a private non-TTY pipe. EOF, split/malformed data or
    # a missing parent is a veto, not permission to try again.
    sys.stdout.buffer.write(_GATE)
    sys.stdout.buffer.flush()
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        return bool(selector.select(5)) and os.read(fd, len(_CONTINUE) + 1) == _CONTINUE


def main() -> int:
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    if sys.platform != "linux" or len(sys.argv) != 2:
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        _posture(_ROOT)
        status = run_lane(_ROOT, sys.argv[1], permit=_permit, stopping=lambda: stopping)
        if status not in {*_OUTCOMES, "unknown"}:
            status = "unknown"
    except Exception:
        # A caller cannot infer no effect from an interrupted/failed exchange.
        status = "unknown"
    print(json.dumps({"status": status}, separators=(",", ":")), flush=True)
    return _OUTCOMES.get(status, 1)


if __name__ == "__main__":
    raise SystemExit(main())
