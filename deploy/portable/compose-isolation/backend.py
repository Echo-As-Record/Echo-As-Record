"""Single-threaded, trusted local supervisor primitive. No RPC, bearer or command input."""

import ctypes as C
import errno
import fcntl
import os
import resource
import shutil
import socket
import stat
import struct
from pathlib import Path

POOL = Path("/pool")
TEMPLATE = Path("/opt/ear-python-root")
FIRST_UID = 20000
# CHOWN, SETGID, SETUID, SYS_CHROOT; in a rootful daemon these are NOT userns-remapped.
CAPS = sum(1 << bit for bit in (0, 6, 7, 18))
# fmt: off
ALLOW = (
    "read", "write", "close", "fstat", "newfstatat", "statx", "lseek", "pread64", "openat",
    "getdents64", "readlink", "readlinkat", "access", "faccessat", "faccessat2", "getcwd",
    "mkdir", "mkdirat", "utimensat", "mmap", "mprotect", "munmap", "mremap", "madvise", "brk",
    "arch_prctl", "rt_sigaction", "rt_sigprocmask", "rt_sigreturn", "sigaltstack",
    "set_tid_address", "set_robust_list", "rseq", "futex", "getrandom", "getpid", "gettid",
    "getuid", "geteuid", "getgid", "getegid", "getgroups", "getresuid", "getresgid",
    "clock_gettime", "clock_nanosleep", "nanosleep", "gettimeofday", "sched_getaffinity",
    "getrlimit", "exit", "exit_group", "execve",
)
# fmt: on


def _status() -> dict[str, str]:
    return dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())


def check_supervisor() -> None:
    status = _status()
    if not (
        os.uname().machine == "x86_64"
        and os.getresuid() == (0, 0, 0)
        and os.getresgid() == (0, 0, 0)
        and all(int(status[k], 16) == CAPS for k in ("CapPrm", "CapEff", "CapBnd"))
        and all(int(status[k], 16) == 0 for k in ("CapInh", "CapAmb"))
        and int(status["NoNewPrivs"]) == 1
        and int(status["Seccomp"]) == 2
        and int(status["Threads"]) == 1
        and os.statvfs("/").f_flag & os.ST_RDONLY
        and not Path("/var/run/docker.sock").exists()
    ):
        raise ValueError("unexpected supervisor execution profile")
    pool = POOL.lstat()
    if POOL.resolve(strict=True) != POOL or (pool.st_uid, pool.st_gid, pool.st_mode) != (
        0,
        0,
        stat.S_IFDIR | 0o700,
    ):
        raise ValueError("untrusted supervisor pool")


def allocate() -> int:
    """Fresh local identity only; never reclaim or adopt. Directory is its reservation."""
    check_supervisor()
    fd = os.open(POOL, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ids = []
        for name in os.listdir(fd):
            n = int(name)
            if n < FIRST_UID or str(n) != name:
                raise ValueError("unknown allocation in pool")
            ids.append(n)
        uid = max(ids, default=FIRST_UID - 1) + 1
        # OS uid_map, inode and byte budgets are real limits. No configured slot count.
        root = POOL / str(uid)
        root.mkdir(mode=0o755)
        # Any interruption leaves the ID reserved. No adoption, repair or recursive delete.
        shutil.copytree(TEMPLATE, root, dirs_exist_ok=True)
        os.chown(root / "work", uid, uid)
        return uid
    finally:
        os.close(fd)


class _Compare(C.Structure):
    _fields_ = [("arg", C.c_uint), ("op", C.c_int), ("a", C.c_uint64), ("b", C.c_uint64)]


def _libseccomp():
    lib = C.CDLL("libseccomp.so.2", use_errno=True)
    signatures = {
        "seccomp_init": (C.c_void_p, [C.c_uint32]),
        "seccomp_syscall_resolve_name": (C.c_int, [C.c_char_p]),
        "seccomp_rule_add": (C.c_int, [C.c_void_p, C.c_uint32, C.c_int, C.c_uint]),
        "seccomp_load": (C.c_int, [C.c_void_p]),
        "seccomp_release": (None, [C.c_void_p]),
    }
    signatures["seccomp_rule_add_array"] = (
        C.c_int,
        [C.c_void_p, C.c_uint32, C.c_int, C.c_uint, C.POINTER(_Compare)],
    )
    for name, (ret, args) in signatures.items():
        func = getattr(lib, name)
        func.restype, func.argtypes = ret, args
    return lib


def _filter(lib) -> None:
    # Native ABI only; libseccomp rejects other architectures. No clone/fork, PID/IPC,
    # socket/connect, recvmsg/SCM_RIGHTS, io_uring, device ioctl, capset, prctl or set*id.
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not ctx:
        raise RuntimeError("seccomp_init")
    try:
        for name in ALLOW:
            nr = lib.seccomp_syscall_resolve_name(name.encode())
            if nr < 0 or lib.seccomp_rule_add(ctx, 0x7FFF0000, nr, 0) != 0:
                raise RuntimeError("unsupported seccomp allowlist")
        # CPython checks its non-inheritable files; never grant F_SETOWN or leases.
        nr = lib.seccomp_syscall_resolve_name(b"fcntl")
        for cmd in (fcntl.F_GETFD, fcntl.F_SETFD, fcntl.F_GETFL):
            cmp = _Compare(1, 4, cmd, 0)  # SCMP_CMP_EQ
            if nr < 0 or lib.seccomp_rule_add_array(ctx, 0x7FFF0000, nr, 1, C.byref(cmp)) != 0:
                raise RuntimeError("unsupported fcntl rule")
        nr = lib.seccomp_syscall_resolve_name(b"ioctl")
        cmp = _Compare(1, 4, 0x5451, 0)  # Linux x86-64 FIOCLEX (close-on-exec)
        if nr < 0 or lib.seccomp_rule_add_array(ctx, 0x7FFF0000, nr, 1, C.byref(cmp)) != 0:
            raise RuntimeError("unsupported close-on-exec ioctl")
        if lib.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp_load")
    finally:
        lib.seccomp_release(ctx)


def spawn(uid: int) -> tuple[int, socket.socket]:
    """Exec only image-selected /worker.py; parent owns returned connected endpoint."""
    check_supervisor()
    if type(uid) is not int or uid < FIRST_UID:
        raise ValueError("invalid lane ID")
    root = POOL / str(uid)
    if root.resolve(strict=True) != root or root.stat().st_uid != 0 or root.stat().st_mode & 0o022:
        raise ValueError("untrusted lane root")
    work = (root / "work").lstat()
    if (work.st_uid, work.st_gid, work.st_mode) != (uid, uid, stat.S_IFDIR | 0o700):
        raise ValueError("incomplete lane")
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    libc = C.CDLL(None, use_errno=True)
    lib = _libseccomp()
    try:
        pid = os.fork()
    except BaseException:
        parent.close()
        child.close()
        raise
    if pid:
        child.close()
        return pid, parent
    # Never return or run Python shutdown handlers in the privileged fork.
    try:
        os.dup2(child.fileno(), 3, inheritable=True)
        os.set_inheritable(3, True)
        with open(os.devnull, "r+b", buffering=0) as null:
            for fd in range(3):
                os.dup2(null.fileno(), fd, inheritable=True)
        if libc.close_range(4, C.c_uint(-1), 0) != 0:
            os._exit(121)
        os.chroot(root)
        os.chdir("/")
        os.setgroups([])
        os.setresgid(uid, uid, uid)
        os.setresuid(uid, uid, uid)
        if os.getresgid() != (uid,) * 3 or os.getresuid() != (uid,) * 3 or os.getgroups():
            os._exit(122)
        os.umask(0o077)
        os.chdir("/work")
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        _filter(lib)
        binary = "/usr/local/bin/python3.12"
        os.execve(binary, [binary, "-ISB", "/worker.py"], {"LANG": "C.UTF-8"})
    except BaseException:
        os._exit(123)


def authenticated_read(sock: socket.socket, pid: int, uid: int) -> bytes:
    """Private SEQPACKET only: bind each bounded record to actual kernel sender credentials."""
    raw, ancillary, flags, _ = sock.recvmsg(1024, socket.CMSG_SPACE(12))
    if flags & (socket.MSG_TRUNC | socket.MSG_CTRUNC) or not raw or len(ancillary) != 1:
        raise PermissionError("invalid lane record")
    level, kind, data = ancillary[0]
    if (level, kind) != (socket.SOL_SOCKET, socket.SCM_CREDENTIALS) or len(data) != 12:
        raise PermissionError("missing lane identity")
    if struct.unpack("=iII", data) != (pid, uid, uid):
        raise PermissionError("wrong lane identity")
    return raw
