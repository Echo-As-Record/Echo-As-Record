"""Root-only restricted CPU launcher. No plugin imports, media parsing or caller paths."""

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
from contextlib import ExitStack
from pathlib import Path

ENDPOINT = Path("/run/ear-recording/broker.sock")
CLIENT = 10001
TASKS = range(400000, 500000)
BLOCK = 32768
MAX_TASKS = 4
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


def require(ok: object) -> None:
    if not ok:
        raise ValueError("rejected restricted recording request")


def command(header: bytes) -> tuple[str, ...]:
    require(0 < len(header) <= 2048)
    argv = tuple(header.decode("ascii").split("\0"))
    if argv in DECODER:
        return argv
    if len(argv) < 3 or argv[0] != "recognize" or argv[2] != "cpu-cpu-cpu":
        raise ValueError("unexpected command")
    op = argv[1]
    rest = argv[3:]
    stage = None
    if len(rest) >= 2 and rest[0] == "--ear-stage":
        stage = rest[1]
        require(stage in ("speech", "ambient"))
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


def execute(
    jail: Path,
    scratch: Path,
    uid: int,
    argv: tuple[str, ...],
    source: int,
    output: int,
    parent: int,
) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    os.dup2(source, 0)
    os.dup2(output, 1)
    os.dup2(os.open("/dev/null", os.O_WRONLY), 2)
    require(LIBC.close_range(3, ctypes.c_uint(-1), 0) == 0)
    require(LIBC.prctl(38, 1, 0, 0, 0) == 0)
    os.chroot(jail)
    os.chdir("/work/" + scratch.name)
    os.setgroups([])
    os.setresgid(uid, uid, uid)
    os.setresuid(uid, uid, uid)
    # Credential changes clear PDEATHSIG, so rearm after the permanent drop.
    alive(parent)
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
    peer: socket.socket, source: int | None, output: int, deadline: float, max_in: int, max_out: int
) -> None:
    peer.setblocking(False)
    os.set_blocking(output, False)
    if source is not None:
        os.set_blocking(source, False)
    incoming = outgoing = b""
    eof = False
    while not eof or outgoing:
        check_time(deadline)
        poll = select.poll()
        poll.register(
            peer, (0 if incoming else select.POLLIN) | (select.POLLOUT if outgoing else 0)
        )
        if incoming and source is not None:
            poll.register(source, select.POLLOUT)
        if not eof and not outgoing:
            poll.register(output, select.POLLIN)
        for fd, events in poll.poll(200):
            if fd == peer.fileno():
                require(not events & (select.POLLHUP | select.POLLERR | select.POLLNVAL))
                if events & select.POLLIN:
                    if source is None:
                        raise ValueError("unexpected data after EOF")
                    chunk = packet(peer, BLOCK + 1)
                    if chunk == b"E":
                        os.close(source)
                        source = None
                    else:
                        require(chunk[:1] == b"D" and len(chunk) > 1)
                        incoming = chunk[1:]
                        max_in -= len(incoming)
                        require(max_in >= 0)
                if events & select.POLLOUT:
                    require(peer.send(outgoing) == len(outgoing))
                    outgoing = b""
            elif fd == output:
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


def run(peer: socket.socket, jail: Path, uid: int) -> None:
    peer.settimeout(5)
    argv = command(packet(peer, 2048))
    model = argv[0] == "recognize"
    session = argv[1] == "--session"
    deadline = time.monotonic() + (7200 if session else 300 if model else 65)
    with ExitStack() as stack:
        writer = None
        if model:
            source, writer = os.pipe()
            stack.callback(close, writer)
        else:
            source = os.memfd_create("recording", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
        stack.callback(close, source)
        if not model:
            stage(peer, source, deadline, argv[1] == "-version")
        reader, output = os.pipe()
        stack.callback(close, reader)
        stack.callback(close, output)
        scratch = jail / "work" / str(uid)
        scratch.mkdir(mode=0o700)
        stack.callback(shutil.rmtree, scratch)
        os.chown(scratch, uid, uid)
        parent = os.getpid()
        pid = os.fork()
        if pid == 0:
            try:
                execute(jail, scratch, uid, argv, source, output, parent)
            finally:
                os._exit(125)
        try:
            os.close(source)
            os.close(output)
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
    uid = TASKS.start + secrets.randbelow(len(TASKS))
    parent = os.getpid()
    listener.settimeout(0.25)
    try:
        while not STOP:
            for pid in list(children):
                if os.waitpid(pid, os.WNOHANG)[0]:
                    del children[pid]
            try:
                peer, _ = listener.accept()
            except TimeoutError:
                continue
            with peer:
                if not authorized(peer) or len(children) >= MAX_TASKS:
                    continue
                while uid in children.values():
                    uid = TASKS.start + (uid + 1 - TASKS.start) % len(TASKS)
                pid = os.fork()
                if not pid:
                    try:
                        listener.close()
                        alive(parent)
                        run(peer, jail, uid)
                    finally:
                        os._exit(0)
                children[pid] = uid
                uid = TASKS.start + (uid + 1 - TASKS.start) % len(TASKS)
    finally:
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
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(ENDPOINT))
        try:
            os.chown(ENDPOINT, 0, CLIENT)
            listener.listen(MAX_TASKS)
            ENDPOINT.chmod(0o660)
            serve(listener, jail)
        finally:
            ENDPOINT.unlink()


if __name__ == "__main__":
    profile = importlib.import_module("ear_instance").installed()
    ENDPOINT = profile.media / "broker.sock"
    CLIENT, TASKS = profile.user, profile.tasks
    main()
