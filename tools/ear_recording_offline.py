#!/usr/bin/env python3
"""Private audio RPC, Linux only. See deploy/Dockerfile.recording-offline for launch policy.

Install shims: install-shims DIR DECODE_SOCKET RECOGNIZE_SOCKET [--server-uid 0].
Lanes: server decode | server recognize --model-profile LABEL [--peer-uid 10001].
Omit UID flags for same-UID operation; use both flags for the split-UID topology.
Host only: render-recognize DEVICE_CONFIG --model-profile LABEL prints JSON with
named devices and server_argv (arguments after "server" in the image entrypoint).
The opt-in file is a separate UTF-8 JSON object with exactly moss_device,
ecapa_device, panns_device (cpu/cuda). It must be a 0600 file in a host-owned 0700
trusted directory, not an API settings store, RPC input, or a container mount.
The operator maintains it (use atomic replacement). Rendering does not start a
lane or validate hardware. Without --model-devices the server remains unchanged.
One request per connection (do NOT half-close); close to cancel. Bytes only, no
SCM_RIGHTS. No production paths, IDs, secrets, subprocess stderr or logs cross RPC.
"""

from __future__ import annotations

import argparse
import ctypes
import fcntl
import json
import os
import re
import select
import shlex
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import BinaryIO

MAGIC = b"EAO1"
FRAME = struct.Struct("!4sBI")
PROBE, AAC, ALAC, RECOGNIZE = 1, 2, 3, 4
# Distinct opcodes: an old daemon must reject, not silently run its own profile.
TASK_PROFILES = {"cuda-cpu-cpu": 5, "cpu-cpu-cpu": 6}
_RECOGNITION_OPS = {RECOGNIZE, *TASK_PROFILES.values()}
OK, FAILED, PARTIAL = 0, 1, 3
BLOCK = 65_536
MOV_CAP = 128 << 20
WAV_CAP = 2 * 16_000 * 30 + BLOCK
# Linux UAPI; not all Python builds expose these fcntl constants.
_ADD_SEALS = getattr(fcntl, "F_ADD_SEALS", 1033)
_ALL_SEALS = 0x000F  # seal, shrink, grow, write
PROBE_CAP = 16 << 20
PCM_CAP = 2 * (16_000 * 31 * 60 + 1024)  # Including a short final AAC packet's padding.
JSON_CAP = 4 << 20
STDERR_CAP = BLOCK
TIME_BYTES = 54
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z")
PROFILE = re.compile(r"[A-Za-z0-9._-]{1,128}")
SOCKET = Path("/run/ear-offline/execution.sock")
SCRATCH = Path("/tmp")
_SPLIT_CLIENT_UID = 10001
_SPLIT_SERVER_UID = 0
_UCRED = struct.Struct("=iII")
_DEVICE_FIELDS = ("moss_device", "ecapa_device", "panns_device")
_DEVICE_CONFIG_CAP = 512
_DEVICE_CHOICES = ("cpu", "cuda")
_STOCK_DEVICES = ("cuda", "cpu", "cpu")
# Approval is for an entire tuple and its pinned worker, never independent device
# switches. Do not add a tuple until its bundle, resource limits and isolation
# are validated. The current recognize lane still requires the stock GPU mounts.
_APPROVED_RECOGNIZERS: dict[tuple[str, ...], tuple[str, ...]] = {
    _STOCK_DEVICES: ("ear_recording_offline_cuda.py", "--device", "cuda"),
}

# Deliberate copy of the narrow FFmpegDecoder interface. The sandbox image does
# not need Ear adapter/storage dependencies; a parity test guards these templates.
_GLOBAL = ("-hide_banner", "-loglevel", "error", "-max_alloc", "16777216")
_MOV = (
    "-protocol_whitelist",
    "fd",
    "-format_whitelist",
    "mov",
    "-max_streams",
    "1",
    "-err_detect",
    "explode",
    "-f",
    "mov",
    "-enable_drefs",
    "0",
    "-use_absolute_path",
    "0",
)
PROBE_ARGS = (
    *_GLOBAL,
    "-threads",
    "1",
    *_MOV,
    "-codec_whitelist",
    "aac,alac",
    "-show_entries",
    "stream=codec_name,profile,codec_type,channels,sample_rate,time_base,start_pts,duration_ts"
    ":packet=pts,duration,pos,size:packet_side_data=side_data_type,skip_samples,discard_padding",
    "-of",
    "json=compact=1",
    "fd:",
)


def pcm_args(codec: str) -> tuple[str, ...]:
    return (
        *_GLOBAL,
        "-nostdin",
        "-xerror",
        "-filter_threads",
        "1",
        "-threads",
        "1",
        *_MOV,
        "-codec_whitelist",
        codec,
        "-c:a",
        codec,
        "-i",
        "fd:",
        "-map",
        "0:a:0",
        "-vn",
        "-sn",
        "-dn",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        "-threads:a",
        "1",
        "-f",
        "s16le",
        "pipe:1",
    )


class Rejected(Exception):
    """Invalid, expired, cancelled, over limit, or failed execution."""


class DevicesUnavailable(Rejected):
    """Well-formed device tuple without an approved recognizer."""


class CleanupFailed(Exception):
    """Fatal to the lane; PID 1 exits so the kernel tears down the PID namespace."""


@dataclass(frozen=True)
class Operation:
    argv: tuple[str, ...]
    input_cap: int
    output_cap: int
    seconds: float


def operations(
    lane: str, profile: str | None, devices: tuple[str, ...] | None = None
) -> dict[int, Operation]:
    if lane == "decode" and profile is None and devices is None:
        return {
            PROBE: Operation(("/usr/bin/ffprobe", *PROBE_ARGS), MOV_CAP, PROBE_CAP, 60),
            AAC: Operation(("/usr/bin/ffmpeg", *pcm_args("aac")), MOV_CAP, PCM_CAP, 60),
            ALAC: Operation(("/usr/bin/ffmpeg", *pcm_args("alac")), MOV_CAP, PCM_CAP, 60),
        }
    if lane != "recognize" or profile is None or PROFILE.fullmatch(profile) is None:
        raise Rejected
    # The pinned worker takes a separate profile argument, not an option token.
    _require(devices is None or not profile.startswith("-"))
    selected = _STOCK_DEVICES if devices is None else devices
    worker = _APPROVED_RECOGNIZERS.get(selected)
    if worker is None:
        raise DevicesUnavailable
    script, *device_args = worker
    table = {
        RECOGNIZE: Operation(
            (
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).with_name(script)),
                "--offline-isolated",
                *device_args,
                "--model-profile",
                profile,
                "--source",
                "/source",
                "--moss",
                "/assets/moss/snapshots/e8681d68e7042738ffca8ac8212bc8fcb1131ab8",
                "--ecapa",
                "/assets/ecapa/snapshots/0f99f2d0ebe89ac095bcc5903c4dd8f72b367286",
                "--panns-checkpoint",
                "/assets/panns/Cnn14_DecisionLevelMax.pth",
                "--panns-labels",
                "/assets/panns/class_labels_indices.csv",
            ),
            WAV_CAP,
            JSON_CAP,
            243,
        ),
    }

    # The placement-specific opcode can only address this exact approved tuple.
    if selected == _STOCK_DEVICES:
        table[TASK_PROFILES["cuda-cpu-cpu"]] = table[RECOGNIZE]
    return table


def _require(ok: bool) -> None:
    if not ok:
        raise Rejected


def _read_device_config(path: Path) -> tuple[str, ...]:
    # Only the host renderer reads this. Pin each directory during traversal;
    # no symlink or untrusted ancestor may redirect the operator's selection.
    _require(path.anchor == "/" and bool(path.name) and ".." not in path.parts)
    uid = os.geteuid()
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    directory = os.open("/", flags)
    try:
        for part in path.parts[1:-1]:
            parent = os.fstat(directory)
            _require(parent.st_uid in (0, uid))
            _require(not parent.st_mode & 0o022 or bool(parent.st_mode & stat.S_ISVTX))
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        parent = os.fstat(directory)
        _require(parent.st_uid == uid and stat.S_IMODE(parent.st_mode) == 0o700)
        with os.fdopen(
            os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                dir_fd=directory,
            ),
            "rb",
        ) as handle:
            before = os.fstat(handle.fileno())
            _require(stat.S_ISREG(before.st_mode) and before.st_uid == uid)
            _require(stat.S_IMODE(before.st_mode) == 0o600 and before.st_nlink == 1)
            _require(0 < before.st_size <= _DEVICE_CONFIG_CAP)
            raw = handle.read(_DEVICE_CONFIG_CAP + 1)
            after = os.fstat(handle.fileno())
            _require(
                len(raw) == before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns
                and before.st_ctime_ns == after.st_ctime_ns
            )
    finally:
        os.close(directory)

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        fields = dict(pairs)
        _require(len(fields) == len(pairs))
        return fields

    config = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    _require(isinstance(config, dict) and config.keys() == set(_DEVICE_FIELDS))
    devices = tuple(config[key] for key in _DEVICE_FIELDS)
    _require(all(isinstance(device, str) and device in _DEVICE_CHOICES for device in devices))
    return devices


def _timestamps(start: str, end: str) -> tuple[str, str]:
    def parse(text: str) -> datetime:
        if len(text) == 20 and text.endswith("Z"):
            text = text[:-1] + ".000000Z"
        _require(STAMP.fullmatch(text) is not None)
        return datetime.fromisoformat(text)

    first, last = parse(start), parse(end)
    _require(timedelta(milliseconds=999) <= last - first <= timedelta(milliseconds=30_001))
    return (
        first.isoformat(timespec="microseconds").replace("+00:00", "Z"),
        last.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    )


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise Rejected
    return left


def _wait(
    watched: tuple[tuple[int, int], ...], deadline: float, guard: Callable[[], None]
) -> list[tuple[int, int]]:
    poll = select.poll()
    for fd, mask in watched:
        poll.register(fd, mask)
    while True:
        guard()
        if ready := poll.poll(min(50, max(1, int(_remaining(deadline) * 1000)))):
            guard()
            _remaining(deadline)
            return ready


def _peer(sock: socket.socket, expected_uid: int | None) -> None:
    # Credentials are mapped into the receiving process's user namespace.
    # Do not require a visible PID: these peers may have private PID namespaces.
    _, uid, _ = _UCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size))
    _require(uid == (os.geteuid() if expected_uid is None else expected_uid))


def _check_explicit_uid(uid: int) -> None:
    # Never authorize the kernel sentinel for a peer that is not mapped here.
    _require(uid != int(Path("/proc/sys/kernel/overflowuid").read_text()))


def _read(sock: socket.socket, size: int, deadline: float, guard: Callable[[], None]) -> bytearray:
    data = bytearray()
    while len(data) < size:
        _wait(((sock.fileno(), select.POLLIN),), deadline, guard)
        part = sock.recv(min(BLOCK, size - len(data)))
        _require(bool(part))
        data.extend(part)
    return data


def _send(
    sock: socket.socket, data: bytes | bytearray, deadline: float, guard: Callable[[], None]
) -> None:
    view = memoryview(data)
    while view:
        _wait(((sock.fileno(), select.POLLOUT),), deadline, guard)
        n = sock.send(view[:BLOCK])
        _require(n > 0)
        view = view[n:]


def _socket_quiet(sock: socket.socket, stop: Callable[[], None]) -> None:
    stop()
    # EOF (including SHUT_WR), reset, and trailing/pipelined data all cancel.
    # Do not read ancillary data or pass the socket to the child.
    try:
        sock.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return
    raise Rejected


def _collect(
    child: subprocess.Popen[bytes], cap: int, deadline: float, guard: Callable[[], None]
) -> tuple[int, bytearray]:
    assert child.stdout is not None and child.stderr is not None
    stdout, stderr = child.stdout.fileno(), child.stderr.fileno()
    poll = select.poll()
    open_fds = {stdout, stderr}
    for fd in open_fds:
        os.set_blocking(fd, False)
        poll.register(fd, select.POLLIN)
    data = bytearray()
    diagnostics = 0
    while True:
        guard()
        left = _remaining(deadline)
        # Keep the leader unreaped until killpg, to pin the group ID.
        exit_info = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if exit_info is not None:
            if exit_info.si_code != os.CLD_EXITED or exit_info.si_status not in (0, 3):
                raise Rejected
            if not open_fds:
                return exit_info.si_status, data
        ready = poll.poll(0 if exit_info is not None else min(50, max(1, int(left * 1000))))
        if exit_info is not None and not ready:
            raise Rejected  # A descendant inherited a pipe and did not close it.
        for fd, _ in ready:
            limit = cap - len(data) if fd == stdout else STDERR_CAP - diagnostics
            try:
                part = os.read(fd, min(BLOCK, limit + 1))
            except BlockingIOError:
                continue
            _require(len(part) <= limit)
            if not part:
                poll.unregister(fd)
                open_fds.remove(fd)
            elif fd == stdout:
                data.extend(part)
            else:
                diagnostics += len(part)


def _cleanup(child: subprocess.Popen[bytes]) -> bool:
    """Kill the group, then kill/reap adopted descendants even if they called setsid."""
    deadline = time.monotonic() + 2
    adopted = False
    try:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait(timeout=max(0, deadline - time.monotonic()))
        while time.monotonic() < deadline:
            try:
                os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return adopted
            adopted = True
            # Single thread, single request, private PID namespace. Only we reap
            # our children, so a listed live PID cannot be recycled before kill.
            for pid in Path("/proc/thread-self/children").read_text(encoding="ascii").split():
                with suppress(ProcessLookupError):
                    os.kill(int(pid), signal.SIGKILL)
            time.sleep(0.01)
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    raise CleanupFailed


def _run(
    argv: tuple[str, ...],
    source: BinaryIO,
    tmp: str,
    cap: int,
    deadline: float,
    guard: Callable[[], None],
) -> tuple[int, bytearray]:
    guard()
    _remaining(deadline)
    child = subprocess.Popen(
        (
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(__file__).with_name("ear_recording_offline_jail.py")),
            *argv,
        ),
        stdin=source,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
        cwd=tmp,
        env={"TMPDIR": tmp},
        bufsize=0,
    )
    assert child.stdout is not None and child.stderr is not None
    try:
        result = _collect(child, cap, deadline, guard)
    finally:
        with child.stdout, child.stderr:
            adopted = _cleanup(child)
    _require(not adopted)
    return result


@contextmanager
def _job_dir(scratch: Path) -> Iterator[str]:
    job = tempfile.TemporaryDirectory(prefix="ear-audio-", dir=scratch)
    try:
        yield job.name
    finally:
        try:
            job.cleanup()
        except OSError:
            # Do not start another job with someone else's audio on disk.
            raise CleanupFailed from None


def _job(
    sock: socket.socket,
    start: float,
    table: dict[int, Operation],
    scratch: Path,
    stop: Callable[[], None],
) -> tuple[int, bytearray, float]:
    magic, op, size = FRAME.unpack(_read(sock, FRAME.size, start + 3, stop))
    _require(magic == MAGIC and op in table)
    rule = table[op]
    _require((44 if op in _RECOGNITION_OPS else 1) <= size <= rule.input_cap)
    deadline = start + rule.seconds
    upload = min(start + 15, deadline)
    argv = rule.argv
    if op in _RECOGNITION_OPS:
        stamp = _read(sock, TIME_BYTES, upload, stop).decode("ascii")
        start_at, end_at = _timestamps(stamp[:27], stamp[27:])
        argv = (*argv, "--started-at", start_at, "--ended-at", end_at)
    with os.fdopen(
        os.memfd_create("ear-audio", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING), "w+b"
    ) as src:
        while size:
            part = _read(sock, min(BLOCK, size), upload, stop)
            _require(src.write(part) == len(part))
            size -= len(part)
        src.seek(0)
        fcntl.fcntl(src.fileno(), _ADD_SEALS, _ALL_SEALS)

        def guard() -> None:
            _socket_quiet(sock, stop)

        with _job_dir(scratch) as tmp:
            code, data = _run(argv, src, tmp, rule.output_cap, deadline, guard)
    if code == PARTIAL and op in _RECOGNITION_OPS:
        return PARTIAL, bytearray(), deadline
    _require(code == 0 and bool(data))
    return OK, data, deadline


@contextmanager
def _listener(path: Path, *, split_uid: bool = False) -> Iterator[socket.socket]:
    parent = path.parent.lstat()
    _require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid())
    _require(stat.S_IMODE(parent.st_mode) == (0o711 if split_uid else 0o700))
    with (
        os.fdopen(
            os.open(
                path.with_suffix(".lock"),
                os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK | os.O_RDWR,
                0o600,
            ),
            "rb",
        ) as lock,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
    ):
        info = os.fstat(lock.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1)
        if split_uid:
            _require(stat.S_IMODE(info.st_mode) == 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            info = path.lstat()
        except FileNotFoundError:
            pass
        else:
            _require(stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid())
            # The lock excludes other instances. Do not touch even an unlocked live listener.
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.setblocking(False)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise Rejected
        listener.bind(str(path))
        try:
            path.chmod(0o622 if split_uid else 0o600)
            listener.listen(1)
            yield listener
        finally:
            with suppress(FileNotFoundError):
                path.unlink()


def _prctl(option: int, value: int) -> None:
    if ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "prctl")


def serve(
    path: Path, table: dict[int, Operation], scratch: Path, *, peer_uid: int | None = None
) -> None:
    """Run serially, without any other children or threads. CLI requires PID 1."""
    if peer_uid is not None:
        _require(peer_uid == _SPLIT_CLIENT_UID)
        _check_explicit_uid(peer_uid)
    _prctl(4, 0)  # PR_SET_DUMPABLE: child must not access daemon's /proc/{pid}/fd.
    _prctl(36, 1)  # PR_SET_CHILD_SUBREAPER (also used by host-side tests).
    stopping = False

    def request_stop(*_: object) -> None:
        nonlocal stopping
        stopping = True

    def stop() -> None:
        if stopping:
            raise Rejected

    os.umask(0o077)
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    # Probe the actual in-container seccomp/Landlock combination *before*
    # exposing a socket. No model imports, audio parsing or CUDA at startup.
    with _job_dir(scratch) as tmp, open(os.devnull, "rb") as stdin:
        code, output = _run(
            (sys.executable, "-I", "-S", "-B", "-c", "print('ready')"),
            stdin,
            tmp,
            16,
            time.monotonic() + 5,
            stop,
        )
        _require(code == 0 and output == b"ready\n")
    with _listener(path, split_uid=peer_uid is not None) as listener:
        listener.settimeout(0.1)
        while not stopping:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            with conn:
                # Unauthorized peers get no reply and cannot reach any recv (even
                # MSG_PEEK on the error path), input buffering, or job setup.
                try:
                    _peer(conn, peer_uid)
                except (Rejected, OSError, struct.error):
                    continue
                conn.setblocking(False)
                try:
                    status, data, deadline = _job(conn, time.monotonic(), table, scratch, stop)
                except (Rejected, OSError, ValueError, subprocess.SubprocessError):
                    # Malformed/failed jobs get only a fixed rejection; timeout or
                    # cancellation is also allowed to close without a reply.
                    status, data, deadline = FAILED, bytearray(), time.monotonic() + 0.05
                try:
                    guard = partial(_socket_quiet, conn, stop)
                    _send(conn, FRAME.pack(MAGIC, status, len(data)), deadline, guard)
                    _send(conn, data, deadline, guard)
                except (Rejected, OSError):
                    pass


def _parent_alive() -> None:
    # Existing trusted callers give the shim a stdout pipe. HUP/ERR is immediate
    # even when the shim has nothing to write. Do not depend on PPID or env vars.
    poll = select.poll()
    poll.register(1, 0)
    _require(not poll.poll(0))


def _read_wav(deadline: float) -> bytearray:
    data = bytearray()
    while True:
        _wait(((0, select.POLLIN),), deadline, _parent_alive)
        part = os.read(0, min(BLOCK, WAV_CAP + 1 - len(data)))
        if not part:
            _require(len(data) >= 44)
            return data
        data.extend(part)
        _require(len(data) <= WAV_CAP)


def _client_call(
    path: str, name: str, args: tuple[str, ...], *, server_uid: int | None = None
) -> int:
    if server_uid is not None:
        _require(server_uid == _SPLIT_SERVER_UID)
        _check_explicit_uid(server_uid)
    start = time.monotonic()
    metadata = b""
    wav = bytearray()
    if name == "recognize":
        op = RECOGNIZE
        if args[:1] == ("--ear-placement",):
            _require(len(args) == 6 and args[1] in TASK_PROFILES)
            op = TASK_PROFILES[args[1]]
            args = args[2:]
        _require(len(args) == 4 and args[0] == "--started-at" and args[2] == "--ended-at")
        metadata = "".join(_timestamps(args[1], args[3])).encode("ascii")
        cap, deadline = JSON_CAP, start + 244
        wav = _read_wav(min(start + 5, deadline))
        size = len(wav)
    else:
        op, cap, deadline = PROBE, PROBE_CAP, start + 60
        if name == "ffmpeg":
            if args == pcm_args("aac"):
                op = AAC
            elif args == pcm_args("alac"):
                op = ALAC
            else:
                raise Rejected
            cap = PCM_CAP
        else:
            _require(name == "ffprobe" and args == PROBE_ARGS)
        info = os.fstat(0)
        _require(stat.S_ISREG(info.st_mode) and os.lseek(0, 0, os.SEEK_CUR) == 0)
        size = info.st_size
        _require(0 < size <= MOV_CAP)
    _parent_alive()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        # A busy/unavailable lane fails closed rather than blocking in connect.
        sock.setblocking(False)
        sock.connect(path)
        _peer(sock, server_uid)
        _send(sock, FRAME.pack(MAGIC, op, size) + metadata, deadline, _parent_alive)
        if op in _RECOGNITION_OPS:
            _send(sock, wav, deadline, _parent_alive)
        else:
            offset = 0
            while offset < size:
                part = os.pread(0, min(BLOCK, size - offset), offset)
                _require(bool(part))
                _send(sock, part, deadline, _parent_alive)
                offset += len(part)
        magic, code, length = FRAME.unpack(_read(sock, FRAME.size, deadline, _parent_alive))
        _require(
            magic == MAGIC
            and (
                (code == OK and 0 < length <= cap)
                or (not length and (code == FAILED or (op in _RECOGNITION_OPS and code == PARTIAL)))
            )
        )
        reply = _read(sock, length, deadline, _parent_alive)
        _wait(((sock.fileno(), select.POLLIN),), deadline, _parent_alive)
        _require(not sock.recv(1))
    if code != OK:
        return code
    # The trusted parent validates probe/PCM/results again. Never forward a
    # truncated response or any stderr; avoid blocking if the reader goes away.
    os.set_blocking(1, False)
    view = memoryview(reply)
    while view:
        _wait(((1, select.POLLOUT),), deadline, _parent_alive)
        try:
            view = view[os.write(1, view[:BLOCK]) :]
        except BlockingIOError:
            continue
    return OK


def _install(
    directory: Path, decode: str, recognize: str, *, server_uid: int | None = None
) -> None:
    _require(directory.is_absolute())
    for value in (decode, recognize):
        _require(Path(value).is_absolute() and len(os.fsencode(value)) <= 107 and "\0" not in value)
    _require(decode != recognize)
    info = directory.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid())
    _require(stat.S_IMODE(info.st_mode) == 0o700)
    paths = [
        (directory / name, path, name)
        for name, path in (("ffmpeg", decode), ("ffprobe", decode), ("recognize", recognize))
    ]
    _require(not any(os.path.lexists(target) for target, _, _ in paths))
    created: list[Path] = []
    try:
        peer_args = () if server_uid is None else ("--server-uid", str(server_uid))
        for target, path, name in paths:
            cmd = (
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve()),
                "client",
                *peer_args,
                path,
                name,
            )
            with os.fdopen(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o700), "w") as fd:
                created.append(target)
                fd.write(f'#!/bin/sh\nexec {shlex.join(cmd)} "$@"\n')
    except OSError:
        for target in created:
            target.unlink()
        raise


_RO_MODELS = {
    "/source",
    "/assets/pydeps",
    "/assets/moss",
    "/assets/ecapa",
    "/assets/panns/class_labels_indices.csv",
    "/assets/panns/Cnn14_DecisionLevelMax.pth",
    "/usr/lib/x86_64-linux-gnu/libcuda.so.1",
    "/usr/lib/x86_64-linux-gnu/libnvidia-ptxjitcompiler.so.1",
}
_GPU = {"/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm"}
_SYSTEM_MOUNTS = {
    "/",
    "/dev",
    "/dev/pts",
    "/dev/mqueue",
    "/dev/shm",
    *(f"/dev/{name}" for name in ("null", "random", "full", "tty", "zero", "urandom")),
    "/sys",
    "/sys/fs/cgroup",
    "/proc",
    "/etc/hostname",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/sys/firmware",
    "/sys/devices/virtual/powercap",
    *(
        f"/proc/{name}"
        for name in (
            "acpi",
            "asound",
            "bus",
            "fs",
            "interrupts",
            "irq",
            "kcore",
            "keys",
            "latency_stats",
            "sched_debug",
            "scsi",
            "sys",
            "sysrq-trigger",
            "timer_list",
            "timer_stats",
        )
    ),
}


def _mount_policy(mountinfo: str, lane: str, *, split_uid: bool = False) -> None:
    allowed = _SYSTEM_MOUNTS | {str(SOCKET.parent), str(SCRATCH)}
    if lane == "recognize":
        allowed |= _RO_MODELS | _GPU
    found = set()
    for line in mountinfo.splitlines():
        before, after = line.split(" - ", 1)
        _, _, _, root, path, options, *propagation = before.split()
        fs = after.split()[0]
        _require(path in allowed and path not in found)
        found.add(path)
        flags = set(options.split(","))
        if path in _RO_MODELS:
            _require("ro" in flags)
        if path == str(SOCKET.parent) and split_uid:
            # Only a private bind of an inner directory on a local kernel tmpfs.
            # The launcher must still verify the protected host parent/source.
            _require(fs == "tmpfs" and root != "/" and not propagation)
            _require({"rw", "nosuid", "nodev"} <= flags and "ro" not in flags)
        if path == str(SCRATCH):
            _require(fs == "tmpfs" and {"rw", "nosuid", "nodev", "noexec"} <= flags)
    required = {str(SOCKET.parent), str(SCRATCH)}
    if lane == "recognize":
        required |= _RO_MODELS | _GPU
    _require(required <= found)


def _container_policy(lane: str, *, peer_uid: int | None = None) -> None:
    """Fail closed on common mislaunches; separately verify source and asset provenance."""
    _require(sys.platform == "linux" and os.getpid() == 1)
    mapping = Path("/proc/self/uid_map").read_text().splitlines()
    inside, outside, count = map(int, mapping[0].split())
    # Rootless UID 0 maps only the invoking host user, who owns the socket dir.
    _require(os.geteuid() == 0 and inside == 0 and outside > 0 and count == 1)
    if peer_uid is not None:
        ranges = [tuple(map(int, line.split())) for line in mapping[1:]]
        _require(any(first <= peer_uid < first + size for first, _, size in ranges))
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    _require(int(status["CapEff"], 16) == 0 and status["NoNewPrivs"].strip() == "1")
    _require(status["Seccomp"].strip() == "2")
    _require(os.statvfs("/").f_flag & os.ST_RDONLY != 0)
    _require({name for _, name in socket.if_nameindex()} == {"lo"})
    _mount_policy(Path("/proc/self/mountinfo").read_text(), lane, split_uid=peer_uid is not None)
    _require(Path("/sys/fs/cgroup/memory.swap.max").read_text().strip() == "0")
    for file in ("cpu.max", "memory.max", "pids.max"):
        _require(Path("/sys/fs/cgroup", file).read_text().split()[0].isdecimal())


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["client"]:
            args = argv[1:]
            server_uid = None
            # Only generated, leading flags set the peer identity. FFmpeg/model
            # arguments following NAME can never change it.
            if args[:1] == ["--server-uid"]:
                _require(args[:2] == ["--server-uid", str(_SPLIT_SERVER_UID)])
                server_uid, args = _SPLIT_SERVER_UID, args[2:]
            _require(len(args) >= 2)
            return _client_call(args[0], args[1], tuple(args[2:]), server_uid=server_uid)
        if argv[:1] == ["install-shims"]:
            parser = argparse.ArgumentParser(
                prog="ear_recording_offline.py install-shims", allow_abbrev=False
            )
            parser.add_argument("directory", type=Path)
            parser.add_argument("decode_socket")
            parser.add_argument("recognize_socket")
            parser.add_argument("--server-uid", type=int, choices=(_SPLIT_SERVER_UID,))
            args = parser.parse_args(argv[1:])
            _install(
                args.directory,
                args.decode_socket,
                args.recognize_socket,
                server_uid=args.server_uid,
            )
            return 0
        if argv[:1] == ["render-recognize"]:
            parser = argparse.ArgumentParser(
                prog="ear_recording_offline.py render-recognize", allow_abbrev=False
            )
            parser.add_argument("device_config", type=Path, metavar="DEVICE_CONFIG")
            parser.add_argument("--model-profile", required=True, metavar="LABEL")
            args = parser.parse_args(argv[1:])
            devices = _read_device_config(args.device_config)
            operations("recognize", args.model_profile, devices)
            print(
                json.dumps(
                    {
                        "devices": dict(zip(_DEVICE_FIELDS, devices, strict=True)),
                        "server_argv": [
                            "recognize",
                            "--model-profile",
                            args.model_profile,
                            "--model-devices",
                            *devices,
                        ],
                    }
                )
            )
            return 0
        if argv[:1] == ["server"]:
            parser = argparse.ArgumentParser(
                prog="ear_recording_offline.py server", allow_abbrev=False
            )
            parser.add_argument("lane", choices=("decode", "recognize"))
            parser.add_argument("--model-profile")
            parser.add_argument(
                "--model-devices",
                nargs=3,
                action="append",
                choices=_DEVICE_CHOICES,
                metavar="DEVICE",
                help="recognize only; specify once, in MOSS ECAPA PaNNs order",
            )
            parser.add_argument(
                "--task-placements",
                action="store_true",
                help="enable per-job CPU and stock GPU placement on a provisioned recognize lane",
            )
            parser.add_argument("--peer-uid", type=int, choices=(_SPLIT_CLIENT_UID,))
            args = parser.parse_args(argv[1:])
            devices = None
            if args.model_devices is not None:
                _require(len(args.model_devices) == 1)
                devices = tuple(args.model_devices[0])
            table = operations(args.lane, args.model_profile, devices)
            if args.task_placements:
                _require(args.lane == "recognize" and devices is None)
                stock = table[RECOGNIZE]
                cpu = list(stock.argv)
                cpu[cpu.index("--device") + 1] = "cpu"
                table[TASK_PROFILES["cpu-cpu-cpu"]] = Operation(
                    tuple(cpu), stock.input_cap, stock.output_cap, stock.seconds
                )
            _container_policy(args.lane, peer_uid=args.peer_uid)
            serve(SOCKET, table, SCRATCH, peer_uid=args.peer_uid)
            return 0
        if argv in (["--help"], ["-h"]):
            print(__doc__)
            return 0
        raise Rejected
    except DevicesUnavailable:
        print("offline recognition devices unavailable: needs validation", file=sys.stderr)
        return FAILED
    except (Rejected, CleanupFailed, OSError, ValueError, struct.error, subprocess.SubprocessError):
        # The trusted wrapper normally has stderr suppressed. Never echo input,
        # metadata, paths, or subprocess output even when invoked directly.
        print("offline audio request rejected", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
