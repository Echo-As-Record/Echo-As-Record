"""Root-only restricted recording launcher. No plugin imports, media parsing or caller paths."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import importlib
import json
import os
import re
import resource
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import sys
import time
from collections import deque
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from pathlib import Path

ENDPOINT = Path("/run/ear-recording/broker.sock")
CLIENT = 10001
TASKS = range(400000, 500000)
BLOCK = 32768
MAX_TASKS = 4
MAX_ASCEND_RELAYS = 48
MAX_DECODERS = 4
NPU_WORKERS = 6
AMBIENT_WORKERS = 4
RESERVED_SLOTS = NPU_WORKERS + AMBIENT_WORKERS
MAX_POOL_QUEUE = 64
EXPAND_COOLDOWN = 60.0
LIBC = ctypes.CDLL(None, use_errno=True)
STOP = False

# Exact decoder argv, not a list of allowed options: in particular, a second output,
# arbitrary filter graphs, protocols, filenames and caller-specified fds are impossible.
_GLOBAL = "-hide_banner -loglevel error -max_alloc 16777216"
_MOV = (
    "-protocol_whitelist fd -format_whitelist mov -max_streams 1 -err_detect explode "
    "-f mov -enable_drefs 0 -use_absolute_path 0"
)
_PROBE = (
    f"ffprobe {_GLOBAL} -threads 1 {_MOV} -codec_whitelist aac,alac -show_entries "
    "stream=codec_name,profile,codec_type,channels,sample_rate,time_base,start_pts,duration_ts"
    ":packet=pts,duration,pos,size:packet_side_data=side_data_type,skip_samples,discard_padding "
    "-of json=compact=1 fd:"
)
_PCM = (
    f"ffmpeg {_GLOBAL} -nostdin -xerror -filter_threads 1 -threads 1 {_MOV} "
    "-codec_whitelist {codec} -c:a {codec} -i fd: -map 0:a:0 -vn -sn -dn -map_metadata -1 "
    "-map_chapters -1 -ac 1 -ar 16000 -c:a pcm_s16le -threads:a 1 -f s16le pipe:1"
)
DECODER = {
    tuple(cmd.split())
    for cmd in (
        _PROBE,
        _PCM.format(codec="aac"),
        _PCM.format(codec="alac"),
        "ffmpeg -version",
        "ffprobe -version",
    )
}
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


class _Fd:
    """Single-owner file descriptor wrapper to prevent double-close on recycled numbers."""

    __slots__ = ("fd",)

    def __init__(self, fd: int) -> None:
        self.fd: int | None = fd

    def fileno(self) -> int:
        if self.fd is None:
            raise ValueError("closed descriptor")
        return self.fd

    def take(self) -> int:
        fd = self.fileno()
        self.fd = None
        return fd

    def close(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            close(fd)


def require(ok: object) -> None:
    if not ok:
        raise ValueError("rejected restricted recording request")


def command(header: bytes, *, npu: bool = False) -> tuple[str, ...]:
    require(0 < len(header) <= 2048)
    argv = tuple(header.decode("ascii").split("\0"))
    if argv in DECODER:
        return argv
    if (
        len(argv) < 3
        or argv[0] != "recognize"
        or (argv[2] != "cpu-cpu-cpu" and not (npu and argv[2] == "npu-cpu-cpu"))
    ):
        raise ValueError("unexpected command")
    op = argv[1]
    rest = argv[3:]
    stage = None
    if len(rest) >= 2 and rest[0] == "--ear-stage":
        stage = rest[1]
        require(stage in ("speech", "ambient"))
        require(stage != "ambient" or argv[2] == "cpu-cpu-cpu")
        rest = rest[2:]
    if op == "--check":
        require(not rest)
        return argv
    if op == "--session":
        require(stage != "ambient")
    else:
        require(
            op == "--ear-placement"
            and len(rest) >= 4
            and rest[0] == "--started-at"
            and rest[2] == "--ended-at"
            and STAMP.fullmatch(rest[1])
            and STAMP.fullmatch(rest[3])
        )
        rest = rest[4:]
    if rest:
        require(
            stage != "ambient"
            and len(rest) == 1
            and re.fullmatch(r"[01]:[1-9][0-9]{0,2}:[1-9][0-9]{2,3}", rest[0])
        )
        _, rate, maximum = map(int, rest[0].split(":"))
        require(8 <= rate <= 128 and 128 <= maximum <= 2048)
    return argv


def packet(peer: socket.socket, maximum: int) -> bytes:
    # No ancillary buffer: the kernel closes any passed rights, and reports CTRUNC.
    data, ancillary, flags, _ = peer.recvmsg(maximum, 0)
    require(data and not ancillary and not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC))
    return data


def trusted(path: Path, directory: bool = True) -> None:
    info = path.lstat()
    require(info.st_uid == 0 and not info.st_mode & 0o6022)
    require(
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )


def validate(jail: Path, inventory: Path) -> None:
    for path in (jail, *jail.parents, inventory.parent, inventory.parent.parent):
        trusted(path)
    trusted(inventory, False)
    expected = json.loads(inventory.read_bytes())
    require(isinstance(expected, dict) and "entry" in expected and "recognize.py" in expected)
    work = jail / "work"
    trusted(work)
    require(stat.S_IMODE(work.stat().st_mode) == 0o711 and not any(work.iterdir()))
    for path in jail.rglob("*"):
        if path.is_dir():
            trusted(path)
        else:
            trusted(path, False)
            with path.open("rb") as stream:
                require(
                    hashlib.file_digest(stream, "sha256").hexdigest()
                    == expected.pop(path.relative_to(jail).as_posix(), None)
                )
    require(not expected)


def alive(parent: int) -> None:
    require(LIBC.prctl(1, signal.SIGKILL, 0, 0, 0) == 0 and os.getppid() == parent)


def _cpu_slice(cpus: list[int], index: int, width: int) -> set[int] | None:
    if len(cpus) < width:
        return None
    groups = len(cpus) // width
    base = (index % groups) * width
    return set(cpus[base : base + width])


def execute(
    jail: Path,
    scratch: Path,
    uid: int,
    argv: tuple[str, ...],
    source: int,
    output: int,
    parent: int,
    *,
    slot: int = 0,
    omp_threads: int = 2,
    cpus: set[int] | None = None,
) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    os.dup2(source, 0)
    os.dup2(output, 1)
    os.dup2(os.open("/dev/null", os.O_WRONLY), 2)
    require(LIBC.close_range(3, ctypes.c_uint(-1), 0) == 0)
    require(LIBC.prctl(38, 1, 0, 0, 0) == 0)
    if cpus is not None:
        os.sched_setaffinity(0, cpus)
    host = argv == ("ascend",)
    if host:
        os.chdir(scratch)
    else:
        os.chroot(jail)
        os.chdir("/work/" + scratch.name)
    os.setgroups([])
    os.setresgid(uid, uid, uid)
    os.setresuid(uid, uid, uid)
    # Credential changes clear PDEATHSIG, so rearm after the permanent drop.
    alive(parent)
    if host:
        os.execve(
            jail / "ascend",
            ["ascend"],
            ascend_env(scratch, slot=slot, omp_threads=omp_threads),
        )
    os.execve("/entry", ("/entry", *argv), {})


def check_time(deadline: float) -> None:
    if STOP or time.monotonic() >= deadline:
        raise TimeoutError


def stage(peer: socket.socket, fd: int, deadline: float, version: bool) -> None:
    total = 0
    while True:
        check_time(deadline)
        data = packet(peer, BLOCK + 1)
        if data == b"E":
            break
        total += len(data) - 1
        require(not version and data[:1] == b"D" and len(data) > 1 and total <= 128 << 20)
        require(os.write(fd, data[1:]) == len(data) - 1)
    os.lseek(fd, 0, 0)
    fcntl.fcntl(fd, getattr(fcntl, "F_ADD_SEALS", 1033), 15)


def pump(
    peer: socket.socket,
    source: _Fd | None,
    output: _Fd,
    deadline: float,
    max_in: int,
    max_out: int,
) -> None:
    peer.setblocking(False)
    out_fd = output.fileno()
    os.set_blocking(out_fd, False)
    if source is not None:
        os.set_blocking(source.fileno(), False)
    incoming = outgoing = b""
    eof = False
    while not eof or outgoing:
        check_time(deadline)
        poll = select.poll()
        poll.register(
            peer, (0 if incoming else select.POLLIN) | (select.POLLOUT if outgoing else 0)
        )
        if incoming and source is not None:
            poll.register(source.fileno(), select.POLLOUT)
        if not eof and not outgoing:
            poll.register(out_fd, select.POLLIN)
        for fd, events in poll.poll(200):
            if fd == peer.fileno():
                require(not events & (select.POLLHUP | select.POLLERR | select.POLLNVAL))
                if events & select.POLLIN:
                    if source is None:
                        raise ValueError("unexpected data after EOF")
                    chunk = packet(peer, BLOCK + 1)
                    if chunk == b"E":
                        source.close()
                        source = None
                    else:
                        require(chunk[:1] == b"D" and len(chunk) > 1)
                        incoming = chunk[1:]
                        max_in -= len(incoming)
                        require(max_in >= 0)
                if events & select.POLLOUT:
                    require(peer.send(outgoing) == len(outgoing))
                    outgoing = b""
            elif fd == out_fd:
                part = os.read(fd, BLOCK)
                if not part:
                    eof = True
                else:
                    max_out -= len(part)
                    require(max_out >= 0)
                    outgoing = b"D" + part
            else:
                incoming = incoming[os.write(fd, incoming) :]
    peer.settimeout(2)


def close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError as exc:
        if exc.errno != errno.EBADF:
            raise


def _acquire_decoder_slot(gate_fd: int, deadline: float) -> int:
    while True:
        check_time(deadline)
        for index in range(MAX_DECODERS):
            try:
                fcntl.lockf(gate_fd, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, index, os.SEEK_SET)
                return index
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
        time.sleep(0.02)


def _release_decoder_slot(gate_fd: int, index: int) -> None:
    with suppress(OSError):
        fcntl.lockf(gate_fd, fcntl.LOCK_UN, 1, index, os.SEEK_SET)


def ascend_env(scratch: Path, *, slot: int = 0, omp_threads: int = 4) -> dict[str, str]:
    cann = "/usr/local/Ascend/cann-9.0.0"
    driver = "/usr/local/Ascend/driver/lib64"
    return {
        "LANG": "C.UTF-8",
        "USER": "ear-npu",
        "LOGNAME": "ear-npu",
        "HOME": str(scratch),
        "TMPDIR": str(scratch),
        "HF_HOME": str(scratch / "hf"),
        "XDG_CACHE_HOME": str(scratch / "cache"),
        "TORCHINDUCTOR_CACHE_DIR": str(scratch / "inductor"),
        "ASCEND_CACHE_PATH": str(scratch / "cann"),
        "ASCEND_WORK_PATH": str(scratch / "ascend"),
        "ASCEND_PROCESS_LOG_PATH": str(scratch / "logs"),
        "ASCEND_GLOBAL_LOG_LEVEL": "3",
        "EAR_WORKER_SLOT": str(slot),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "TOKENIZERS_PARALLELISM": "false",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": str(omp_threads),
        "MKL_NUM_THREADS": "1",
        "RAYON_NUM_THREADS": "2",
        "ASCEND_HOME_PATH": cann,
        "ASCEND_AICPU_PATH": cann,
        "ASCEND_TOOLKIT_HOME": cann,
        "ASCEND_OPP_PATH": cann + "/opp",
        "LD_LIBRARY_PATH": ":".join(
            [
                "/usr/local/dcmi",
                cann + "/lib64",
                cann + "/lib64/plugin/opskernel",
                cann + "/lib64/plugin/nnengine",
                cann + "/opp/built-in/op_impl/ai_core/tbe/op_tiling",
                driver,
                driver + "/common",
                driver + "/driver",
                "/usr/local/python3.12.13/lib",
            ]
        ),
    }


def terminate(pid: int) -> None:
    # Always unreaped direct children: their numbers cannot have been reused.
    with suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)


def resident(
    stack: ExitStack,
    jail: Path,
    *,
    uids: tuple[int, int] | None = None,
    slot: int = 0,
    omp_threads: int = 4,
    host_cpus: set[int] | None = None,
    feature_cpus: set[int] | None = None,
    pids: list[int] | None = None,
    scratches: list[Path] | None = None,
) -> socket.socket:
    # No model code in this process. Two distinct reserved identities, a private
    # control channel, and a point-to-point feature stream inaccessible to clients.
    cpu_uid, host_uid = uids if uids is not None else (TASKS[-2], TASKS[-1])
    control, worker = socket.socketpair(type=socket.SOCK_SEQPACKET)
    stack.enter_context(control)
    parent = os.getpid()
    with worker, ExitStack() as links:
        left, right = socket.socketpair()
        links.enter_context(left)
        links.enter_context(right)
        for uid, args, source, output, cpus in (
            (cpu_uid, ("features", "--cpu"), right, right, feature_cpus),
            (host_uid, ("ascend",), worker, left, host_cpus),
        ):
            scratch = jail / "work" / str(uid)
            scratch.mkdir(mode=0o700)
            if scratches is not None:
                scratches.append(scratch)
            else:
                stack.callback(shutil.rmtree, scratch)
            os.chown(scratch, uid, uid)
            pid = os.fork()
            if not pid:
                try:
                    execute(
                        jail,
                        scratch,
                        uid,
                        args,
                        source.fileno(),
                        output.fileno(),
                        parent,
                        slot=slot,
                        omp_threads=omp_threads,
                        cpus=cpus,
                    )
                finally:
                    os._exit(125)
            if pids is not None:
                pids.append(pid)
            else:
                stack.callback(terminate, pid)
    return control


_DEFAULT_RESIDENT = resident


@dataclass
class _QueuedJob:
    header: bytes
    source: _Fd
    output: _Fd
    status: socket.socket

    def close(self) -> None:
        self.source.close()
        self.output.close()
        self.status.close()


class _Slot:
    """One resident (features --cpu, ascend) pair with explicit lifecycle and cleanup."""

    def __init__(
        self,
        jail: Path,
        slot: int,
        cpu_uid: int,
        host_uid: int,
        *,
        omp_threads: int,
        host_cpus: set[int] | None,
        feature_cpus: set[int] | None,
    ) -> None:
        self.jail = jail
        self.slot = slot
        self.cpu_uid = cpu_uid
        self.host_uid = host_uid
        self.omp_threads = omp_threads
        self.host_cpus = host_cpus
        self.feature_cpus = feature_cpus
        self.state = "empty"  # empty | idle | busy | retiring | quarantined
        self.warmed = False
        self.stack: ExitStack | None = None
        self.control: socket.socket | None = None
        self.status: socket.socket | None = None
        self.pids: list[int] = []
        self.scratches: list[Path] = []
        self.cooldown_until = 0.0

    def check_children(self) -> None:
        if self.state in ("idle", "busy") and self.pids:
            for pid in list(self.pids):
                reaped, _ = os.waitpid(pid, os.WNOHANG)
                if reaped:
                    self.pids.remove(pid)
                    self.begin_retire()
                    return
        if self.state == "retiring":
            self.poll_retire()

    def spawn(self) -> bool:
        if self.state != "empty":
            return False
        stack = ExitStack()
        try:
            if resident is _DEFAULT_RESIDENT:
                control = resident(
                    stack,
                    self.jail,
                    uids=(self.cpu_uid, self.host_uid),
                    slot=self.slot,
                    omp_threads=self.omp_threads,
                    host_cpus=self.host_cpus,
                    feature_cpus=self.feature_cpus,
                    pids=self.pids,
                    scratches=self.scratches,
                )
            else:
                control = resident(stack, self.jail)
        except Exception:
            stack.close()
            self.cooldown_until = time.monotonic() + EXPAND_COOLDOWN
            self.begin_retire()
            return False
        self.stack = stack
        self.control = control
        self.warmed = False
        self.state = "idle"
        return True

    def assign(self, job: _QueuedJob) -> bool:
        if self.state != "idle" or self.control is None:
            return False
        try:
            self.control.settimeout(2)
            require(
                socket.send_fds(
                    self.control, [job.header], [job.source.fileno(), job.output.fileno()]
                )
                == len(job.header)
            )
        except Exception:
            job.close()
            self.begin_retire()
            return False
        job.source.close()
        job.output.close()
        self.status = job.status
        self.state = "busy"
        return True

    def begin_retire(self) -> None:
        if self.status is not None:
            self.status.close()
            self.status = None
        self.control = None
        if self.stack is not None:
            self.stack.close()
            self.stack = None
        for pid in self.pids:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.warmed = False
        self.state = "retiring"
        self.poll_retire()

    def poll_retire(self) -> None:
        if self.state != "retiring":
            return
        for pid in list(self.pids):
            reaped, _ = os.waitpid(pid, os.WNOHANG)
            if reaped:
                self.pids.remove(pid)
        if self.pids:
            return
        quarantined = False
        while self.scratches:
            scratch = self.scratches.pop()
            try:
                if scratch.exists():
                    shutil.rmtree(scratch)
            except OSError:
                quarantined = True
        self.state = "quarantined" if quarantined else "empty"

    def retire(self) -> None:
        self.begin_retire()
        while self.pids:
            terminate(self.pids.pop())
        self.poll_retire()


class _Pool:
    def __init__(self, slots: list[_Slot], *, serialize_warming: bool) -> None:
        self.slots = slots
        self.serialize_warming = serialize_warming
        self.queue: deque[_QueuedJob] = deque()
        self.expand_after = 0.0

    def close(self) -> None:
        while self.queue:
            self.queue.popleft().close()
        for slot in self.slots:
            slot.retire()

    def fail_waiting(self) -> None:
        while self.queue:
            self.queue.popleft().close()

    def has_viable_capacity(self, now: float) -> bool:
        return any(
            s.state in ("idle", "busy", "retiring")
            or (s.state == "empty" and now >= s.cooldown_until)
            for s in self.slots
        )

    def schedule(self) -> None:
        now = time.monotonic()
        for slot in self.slots:
            slot.check_children()
        while self.queue:
            head = self.queue[0]
            watch = select.poll()
            watch.register(head.status, select.POLLIN)
            if watch.poll(0):
                self.queue.popleft().close()
                continue
            idle = next(
                (
                    s
                    for s in self.slots
                    if s.state == "idle" and (s.warmed or not self.serialize_warming)
                ),
                None,
            )
            if idle is not None:
                job = self.queue.popleft()
                idle.assign(job)
                continue
            unwarmed_busy = any(s.state == "busy" and not s.warmed for s in self.slots)
            if self.serialize_warming and unwarmed_busy:
                break
            cold_idle = next((s for s in self.slots if s.state == "idle"), None)
            if cold_idle is not None:
                job = self.queue.popleft()
                if cold_idle.assign(job) and self.serialize_warming and not cold_idle.warmed:
                    break
                continue
            any_live = any(s.state in ("idle", "busy") for s in self.slots)
            if any_live and now < self.expand_after:
                break
            empty = next(
                (s for s in self.slots if s.state == "empty" and now >= s.cooldown_until), None
            )
            if empty is None:
                if not self.has_viable_capacity(now):
                    self.fail_waiting()
                break
            if not empty.spawn():
                self.expand_after = now + EXPAND_COOLDOWN
                if not self.has_viable_capacity(now):
                    self.fail_waiting()
                continue
            job = self.queue.popleft()
            if not empty.assign(job):
                self.expand_after = now + EXPAND_COOLDOWN
                continue
            if self.serialize_warming and not empty.warmed:
                break


def _build_pools(jail: Path) -> tuple[_Pool, _Pool]:
    allowed = sorted(os.sched_getaffinity(0))
    # Spread CPU feature/ambient peers from the upper half of allowed CPUs so they do not
    # pile onto core 0 or collide with low-numbered housekeeping cores.
    reversed_cpus = list(reversed(allowed))
    reserved = list(TASKS[-2 * RESERVED_SLOTS :])
    npu_slots: list[_Slot] = []
    for i in range(NPU_WORKERS):
        cpu_uid, host_uid = reserved[2 * i], reserved[2 * i + 1]
        npu_slots.append(
            _Slot(
                jail,
                i,
                cpu_uid,
                host_uid,
                omp_threads=4,
                host_cpus=None,  # _Moss pins itself to the NPU's exact DCMI NUMA-local slice.
                feature_cpus=_cpu_slice(reversed_cpus, i, 2),
            )
        )
    ambient_slots: list[_Slot] = []
    for j in range(AMBIENT_WORKERS):
        idx = NPU_WORKERS + j
        cpu_uid, host_uid = reserved[2 * idx], reserved[2 * idx + 1]
        ambient_cpus = _cpu_slice(reversed_cpus, NPU_WORKERS + j, 2)
        ambient_slots.append(
            _Slot(
                jail,
                j,
                cpu_uid,
                host_uid,
                omp_threads=2,
                host_cpus=ambient_cpus,
                feature_cpus=ambient_cpus,
            )
        )
    return (
        _Pool(npu_slots, serialize_warming=True),
        _Pool(ambient_slots, serialize_warming=False),
    )


def _receive_job(queue: socket.socket) -> _QueuedJob | None:
    header, fds, flags, _ = socket.recv_fds(queue, 2048, 3)
    owned = [_Fd(fd) for fd in fds]
    try:
        if not header:
            for item in owned:
                item.close()
            return None
        require(len(owned) == 3 and not flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC))
        source, output, status_fd = owned[0], owned[1], owned[2]
        status = socket.socket(fileno=status_fd.fileno())
        status_fd.take()
    except Exception:
        for item in owned:
            item.close()
        raise
    return _QueuedJob(header, source, output, status)


def dispatch(queue: socket.socket, jail: Path) -> None:
    # Multiplex independent NPU speech and CPU ambient pools without cross-blocking
    # or sharing an inference stream/result buffer across jobs.
    npu_pool, ambient_pool = _build_pools(jail)
    pools = (npu_pool, ambient_pool)
    try:
        while not STOP:
            for pool in pools:
                pool.schedule()
            poll = select.poll()
            accept_more = sum(len(p.queue) for p in pools) < 2 * MAX_POOL_QUEUE
            if accept_more:
                poll.register(queue, select.POLLIN)
            waiting_by_fd: dict[int, tuple[_Pool, _QueuedJob]] = {}
            slot_by_control: dict[int, tuple[_Pool, _Slot]] = {}
            slot_by_status: dict[int, tuple[_Pool, _Slot]] = {}
            for pool in pools:
                for job in pool.queue:
                    fd = job.status.fileno()
                    waiting_by_fd[fd] = (pool, job)
                    poll.register(fd, select.POLLIN)
                for slot in pool.slots:
                    if slot.control is not None:
                        cfd = slot.control.fileno()
                        slot_by_control[cfd] = (pool, slot)
                        poll.register(cfd, select.POLLIN)
                    if slot.state == "busy" and slot.status is not None:
                        sfd = slot.status.fileno()
                        slot_by_status[sfd] = (pool, slot)
                        poll.register(sfd, select.POLLIN)

            raw_events = dict(poll.poll(200))
            if not raw_events:
                continue

            if queue.fileno() in raw_events:
                q_ev = raw_events.pop(queue.fileno())
                if q_ev & (select.POLLHUP | select.POLLERR | select.POLLNVAL) and not (
                    q_ev & select.POLLIN
                ):
                    return
                try:
                    incoming = _receive_job(queue)
                except (OSError, ValueError):
                    incoming = None
                    if q_ev & select.POLLHUP:
                        return
                else:
                    if incoming is None:
                        return
                    argv = tuple(incoming.header.decode("ascii", errors="ignore").split("\0"))
                    target = ambient_pool if argv[3:5] == ("--ear-stage", "ambient") else npu_pool
                    if len(target.queue) >= MAX_POOL_QUEUE:
                        incoming.close()
                    else:
                        target.queue.append(incoming)

            for fd, (pool, job) in waiting_by_fd.items():
                if fd in raw_events:
                    raw_events.pop(fd)
                    with suppress(ValueError):
                        pool.queue.remove(job)
                    job.close()

            handled_slots: set[_Slot] = set()
            for sfd, (pool, slot) in slot_by_status.items():
                if sfd not in raw_events:
                    continue
                raw_events.pop(sfd)
                handled_slots.add(slot)
                cfd = slot.control.fileno() if slot.control is not None else -1
                c_ev = raw_events.pop(cfd, 0)
                # Client disconnected or timed out; retire only this slot so no
                # unread or late bytes can spill into a future task.
                if c_ev & select.POLLIN and slot.control is not None and slot.status is not None:
                    warmed = slot.warmed
                    with suppress(OSError, ValueError):
                        code = packet(slot.control, 1)
                        if code == b"W":
                            require(pool.serialize_warming and not warmed)
                            if slot.control is not None:
                                peek = select.poll()
                                peek.register(slot.control, select.POLLIN)
                                if peek.poll(0):
                                    code = packet(slot.control, 1)
                        if code in (b"\0", b"\x02", b"\x03", b"\x04"):
                            slot.status.sendall(code)
                slot.begin_retire()

            for cfd, (pool, slot) in slot_by_control.items():
                if cfd not in raw_events or slot in handled_slots:
                    continue
                ev = raw_events.pop(cfd)
                if slot.control is None:
                    continue
                now = time.monotonic()
                if ev & (select.POLLERR | select.POLLNVAL) or (
                    (ev & select.POLLHUP) and not (ev & select.POLLIN)
                ):
                    was_unwarmed = slot.state == "busy" and not slot.warmed
                    if was_unwarmed:
                        slot.cooldown_until = now + EXPAND_COOLDOWN
                    slot.begin_retire()
                    if was_unwarmed:
                        pool.expand_after = now + EXPAND_COOLDOWN
                        if not pool.has_viable_capacity(now):
                            pool.fail_waiting()
                    continue
                if slot.state == "busy" and slot.status is not None:
                    status = slot.status
                    was_unwarmed = not slot.warmed
                    try:
                        code = packet(slot.control, 1)
                        if code == b"W":
                            require(pool.serialize_warming and not slot.warmed)
                            slot.warmed = True
                            continue
                        require(code in (b"\0", b"\x02", b"\x03", b"\x04"))
                    except (OSError, ValueError):
                        if was_unwarmed:
                            slot.cooldown_until = now + EXPAND_COOLDOWN
                            pool.expand_after = now + EXPAND_COOLDOWN
                        slot.begin_retire()
                        if was_unwarmed and not pool.has_viable_capacity(now):
                            pool.fail_waiting()
                    else:
                        if not pool.serialize_warming and code == b"\0":
                            slot.warmed = True
                        slot.status = None
                        try:
                            status.sendall(code)
                        except OSError:
                            status.close()
                            slot.begin_retire()
                        else:
                            status.close()
                            slot.state = "idle"
                else:
                    # Unexpected bytes on an idle control channel.
                    slot.begin_retire()
    finally:
        for pool in pools:
            pool.close()


def forward(
    queue: socket.socket,
    header: bytes,
    source: _Fd,
    output: _Fd,
    peer: socket.socket,
    writer: _Fd,
    reader: _Fd,
    deadline: float,
    max_in: int,
    max_out: int,
) -> None:
    status, notify = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with status:
        with notify:
            require(
                socket.send_fds(
                    queue, [header], [source.fileno(), output.fileno(), notify.fileno()]
                )
                == len(header)
            )
        source.close()
        output.close()
        pump(peer, writer, reader, deadline, max_in, max_out)
        watch = select.poll()
        watch.register(status, select.POLLIN)
        watch.register(peer, 0)
        while True:
            check_time(deadline)
            events = dict(watch.poll(100))
            if not events:
                continue
            require(peer.fileno() not in events)
            code = packet(status, 1)
            peer.sendall(b"X" + code)
            return


def run(
    peer: socket.socket,
    jail: Path,
    uid: int,
    queue: socket.socket | None = None,
    decoder_gate: int | None = None,
) -> None:
    peer.settimeout(5)
    header = packet(peer, 2048)
    argv = command(header, npu=queue is not None)
    model = argv[0] == "recognize"
    session = argv[1] == "--session"
    deadline = time.monotonic() + (7200 if session else 300 if model else 65)
    with ExitStack() as stack:
        if not model and decoder_gate is not None:
            slot_idx = _acquire_decoder_slot(decoder_gate, deadline)
            stack.callback(_release_decoder_slot, decoder_gate, slot_idx)
        writer: _Fd | None = None
        if model:
            src_raw, wrt_raw = os.pipe()
            source = _Fd(src_raw)
            writer = _Fd(wrt_raw)
            stack.callback(writer.close)
        else:
            source = _Fd(os.memfd_create("recording", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING))
        stack.callback(source.close)
        if not model:
            stage(peer, source.fileno(), deadline, argv[1] == "-version")
        rdr_raw, out_raw = os.pipe()
        reader = _Fd(rdr_raw)
        output = _Fd(out_raw)
        stack.callback(reader.close)
        stack.callback(output.close)
        max_in = 128 << 20 if session else 0 if argv[1] == "--check" else 960044
        max_out = (
            128 << 20
            if session
            else 4 << 20
            if model
            else 16 << 20
            if argv[0] == "ffprobe"
            else 64 << 20
        )
        if (
            queue is not None
            and model
            and (argv[2] == "npu-cpu-cpu" or argv[3:5] == ("--ear-stage", "ambient"))
        ):
            assert writer is not None
            forward(queue, header, source, output, peer, writer, reader, deadline, max_in, max_out)
            return
        scratch = jail / "work" / str(uid)
        scratch.mkdir(mode=0o700)
        stack.callback(shutil.rmtree, scratch)
        os.chown(scratch, uid, uid)
        parent = os.getpid()
        src_fd = source.fileno()
        out_fd = output.fileno()
        pid = os.fork()
        if pid == 0:
            try:
                execute(jail, scratch, uid, argv, src_fd, out_fd, parent)
            finally:
                os._exit(125)
        try:
            source.close()
            output.close()
            pump(peer, writer, reader, deadline, max_in, max_out)
            # A child closing stdout before exit cannot outlive the deadline or client.
            watch = select.poll()
            watch.register(peer, 0)
            while not os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
                check_time(deadline)
                require(not watch.poll(100))
        finally:
            os.kill(pid, signal.SIGKILL)
            _, status = os.waitpid(pid, 0)
    code = os.waitstatus_to_exitcode(status)
    peer.sendall(bytes((88, code if 0 <= code <= 125 else 125)))


def authorized(peer: socket.socket) -> bool:
    return struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1:] == (
        CLIENT,
        CLIENT,
    )


def stop(*_args: object) -> None:
    global STOP
    STOP = True


def serve(listener: socket.socket, jail: Path) -> None:
    children: dict[int, int] = {}
    tasks = TASKS
    parent = os.getpid()
    queue = manager = decoder_gate = None
    has_ascend = (jail / "ascend").is_file()
    max_children = MAX_ASCEND_RELAYS if has_ascend else MAX_TASKS
    if has_ascend:
        require(len(TASKS) > max_children + 2 * RESERVED_SLOTS)
        tasks = TASKS[: -2 * RESERVED_SLOTS]
        decoder_gate = os.memfd_create("decoder-gate", os.MFD_CLOEXEC)
        os.ftruncate(decoder_gate, MAX_DECODERS)
        queue, inbox = socket.socketpair(type=socket.SOCK_SEQPACKET)
        manager = os.fork()
        if not manager:
            try:
                close(decoder_gate)
                listener.close()
                queue.close()
                alive(parent)
                dispatch(inbox, jail)
            finally:
                os._exit(0)
        inbox.close()
        queue.settimeout(5)
    uid = tasks.start + secrets.randbelow(len(tasks))
    listener.settimeout(0.25)
    try:
        while not STOP:
            if manager:
                require(not os.waitid(os.P_PID, manager, os.WEXITED | os.WNOWAIT | os.WNOHANG))
            for pid in list(children):
                if os.waitpid(pid, os.WNOHANG)[0]:
                    del children[pid]
            if len(children) >= max_children:
                time.sleep(0.02)
                continue
            try:
                peer, _ = listener.accept()
            except TimeoutError:
                continue
            with peer:
                if not authorized(peer):
                    continue
                while uid in children.values():
                    uid = tasks.start + (uid + 1 - tasks.start) % len(tasks)
                pid = os.fork()
                if not pid:
                    try:
                        listener.close()
                        alive(parent)
                        run(peer, jail, uid, queue, decoder_gate)
                    finally:
                        os._exit(0)
                children[pid] = uid
                uid = tasks.start + (uid + 1 - tasks.start) % len(tasks)
    finally:
        if decoder_gate is not None:
            close(decoder_gate)
        if manager and queue is not None:
            queue.close()
            os.kill(manager, signal.SIGTERM)
            os.waitpid(manager, 0)
        for pid in children:
            os.kill(pid, signal.SIGTERM)
        for pid in children:
            os.waitpid(pid, 0)


def main() -> None:
    require(
        len(sys.argv) == 1
        and os.getuid() == os.geteuid() == 0
        and sys.flags.isolated
        and sys.flags.no_site
    )
    require(shutil.rmtree.avoids_symlink_attacks)
    # Keep only stdio even if the host accidentally inherited another descriptor.
    for fd in range(3):
        os.fstat(fd)
    require(LIBC.close_range(3, ctypes.c_uint(-1), 0) == 0)
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    root = Path(__file__).absolute().parent
    jail = root.parents[1] / "recording-jail"
    for directory in ENDPOINT.parents:
        trusted(directory)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    validate(jail, root / "jail.json")
    backlog = 64 if (jail / "ascend").is_file() else MAX_TASKS
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(ENDPOINT))
        try:
            os.chown(ENDPOINT, 0, CLIENT)
            listener.listen(backlog)
            ENDPOINT.chmod(0o660)
            serve(listener, jail)
        finally:
            ENDPOINT.unlink()


if __name__ == "__main__":
    profile = importlib.import_module("ear_instance").installed()
    ENDPOINT = profile.media / "broker.sock"
    CLIENT, TASKS = profile.user, profile.tasks
    main()
