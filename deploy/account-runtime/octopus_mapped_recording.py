#!/usr/bin/env python3
"""Fixed split-UID recording runner; not a scheduler, probe command or lock.

Release bundle MUST provide the reviewed executable client shims in
/opt/ear-c32/offline/{ffmpeg,ffprobe,recognize}. They are not implemented here;
missing shims block admission. Never execute code from the noexec socket binds.
The shims must recheck the server peer on their actual requests: this empty
connection is only a precheck, not a listener/GPU lock or a lifetime guarantee.

The trusted host parent holds the installation's pinned offline lock for the ENTIRE run,
as well as its durable slot, and verifies the actual API's host UID/GID maps
and shared directory pins against the launcher's fixed mapping. This process
cannot inspect the API outside its PID namespace. A numeric UID alone, a ready
probe or a successful empty connection is not that API-view attestation.
"""

from __future__ import annotations

import json
import os
import selectors
import signal
import socket
import stat
import struct
import sys
from collections.abc import Callable
from pathlib import Path

import mapped_recording as gate
import octopus_mapped_launcher as launcher

_ROOT = gate._ROOT
_SHIMS = (
    "/opt/ear-c32/offline/ffmpeg",
    "/opt/ear-c32/offline/ffprobe",
    "/opt/ear-c32/offline/recognize",
)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(gate._NOT_READY)


def _posture(root: Path) -> None:
    _require(sys.platform == "linux")
    # Keep the original six RO/RW paths and capability/NNP gate unchanged.
    gate._posture(root)
    _require(os.getgroups() == [])
    # In this userns SO_PEERCRED uid/gid 0 means HOST 1000, not host root.
    # Check BOTH maps, never infer a host identity merely from uid 10001/0.
    launcher._check_maps()


def _settings(root: Path) -> None:
    config = gate.PrivateSettingsFile(
        root / "config/recording.json",
        gate._MAX_CONFIG_BYTES,
        gate._NOT_READY,
        trusted_parents=True,
    )
    with config.locked(write=False) as directory:
        original = config.read(directory)
    _require(original is not None)
    assert original is not None
    data = gate.load_json_object(original, max_bytes=gate._MAX_CONFIG_BYTES, authority=False)
    _require(
        data.get("offline_sockets") is None
        and data.get("ffmpeg_path") == _SHIMS[0]
        and data.get("ffprobe_path") == _SHIMS[1]
        and data.get("launcher_argv") == [_SHIMS[2]]
    )
    frame = json.dumps(data, separators=(",", ":")).encode() + b"\n"
    _require(len(frame) <= gate._MAX_CONFIG_BYTES)
    # Stock parsing verifies private paths, version, credentials and executable
    # metadata without starting an executable, contacting Storage or a model.
    settings = gate._settings_bytes(frame)
    _require(
        settings.offline_sockets is None
        and settings.ffmpeg == _SHIMS[0]
        and settings.ffprobe == _SHIMS[1]
        and settings.command == (_SHIMS[2],)
        and (settings.spool_root, settings.scratch_dir, settings.module_state_dir)
        == tuple(root / name for name in gate._RW)
    )
    for path in _SHIMS:
        flags = os.statvfs(path).f_flag
        _require(bool(flags & os.ST_RDONLY) and not flags & os.ST_NOEXEC)
    # The config directory is RO and the protected release assembly forbids
    # concurrent host mutation. gate.run_lane re-reads it; no runtime substitution
    # or duplicated policy/lifecycle/grant implementation is installed here.


def _socket_peer(path: Path) -> None:
    with launcher._open_chain(str(path.parent)) as directory:
        parent = os.fstat(directory)
        _require((parent.st_uid, parent.st_gid, parent.st_mode) == (0, 0, stat.S_IFDIR | 0o711))
        flags = os.fstatvfs(directory).f_flag
        expected = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
        _require(flags & expected == expected)
        launcher._no_nested_mounts(str(path.parent))
        before = launcher._check_recording_socket(directory)
        _require(before.st_dev == parent.st_dev)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            probe.connect(str(path))
            peer = probe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            # A host server can be invisible in this PID namespace (pid == 0).
            # UID AND GID, interpreted through the exact maps above, identify it.
            _require(struct.unpack("3i", peer)[1:] == (0, 0))
            after = launcher._check_recording_socket(directory)
            fields = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_ctime_ns")
            _require(all(getattr(before, key) == getattr(after, key) for key in fields))
            parent_after = path.parent.stat(follow_symlinks=False)
            _require(
                all(
                    getattr(parent, key) == getattr(parent_after, key)
                    for key in ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
                )
            )
        # No send/recv, request data, GPU invocation or persistent connection.


def _permit() -> bool:
    gate.sys.stdout.buffer.write(gate._GATE)
    gate.sys.stdout.buffer.flush()
    with selectors.DefaultSelector() as selector:
        selector.register(gate.sys.stdin.fileno(), selectors.EVENT_READ)
        return (
            bool(selector.select(600))
            and os.read(gate.sys.stdin.fileno(), len(gate._CONTINUE) + 1) == gate._CONTINUE
        )


def _run(subject: str, stopping: Callable[[], bool]) -> str:
    _require(type(subject) is str and bool(gate._SUBJECT.fullmatch(subject)))
    _posture(_ROOT)
    if stopping():
        return "stopped"
    _settings(_ROOT)
    for _, target in launcher._RECORDING_BINDS:
        if stopping():
            return "stopped"
        _socket_peer(Path(target) / "execution.sock")
    if stopping():
        return "stopped"
    # No permit pre-consumption: stock preflight -> host veto -> fresh policy ->
    # actual directory.runtime_admission -> local grant write+flush stays intact.
    return gate.run_lane(_ROOT, subject, permit=_permit, stopping=stopping)


def run(subject: str, *, stopping: Callable[[], bool] = lambda: False) -> str:
    """One trusted subject; no caller-supplied root, command, socket or permit."""
    try:
        status = _run(subject, stopping)
        # The stock worker also reports "claimed" after prepare failed. In
        # split-UID offline mode a lost inner transport does not prove that the
        # external decoder/recognizer has drained. Preserve BOTH the durable
        # slot and shared GPU lock until authoritative reconciliation instead
        # of mistaking the local shim's exit for remote execution completion.
        if status == "claimed":
            return "unknown"
        return status if status in {*gate._OUTCOMES, "unknown"} else "unknown"
    except Exception:
        return "unknown"  # Never assert no effect or safe retry after a lost run.


def main() -> int:
    if sys.platform != "linux" or len(sys.argv) != 2:
        return 2
    stopping = False

    def stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    os.umask(0o077)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    status = run(sys.argv[1], stopping=lambda: stopping)
    print(json.dumps({"status": status}, separators=(",", ":")), flush=True)
    return gate._OUTCOMES.get(status, 1)


if __name__ == "__main__":
    raise SystemExit(main())
