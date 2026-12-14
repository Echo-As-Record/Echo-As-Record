"""Single-threaded, trusted local supervisor primitive. No RPC, bearer or command input."""

import ctypes as C
import errno
import fcntl
import os
import re
import resource
import secrets
import shutil
import signal
import socket
import stat
import struct
from pathlib import Path

POOL = Path("/pool")
TEMPLATE = Path("/opt/ear-python-root")
FIRST_UID = 20000
LIMIT_UID = 400000
RESTRICTED = False
LISTENERS = ("control.sock", "storage.sock", "gateway.sock")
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


def configure_restricted(
    base: Path, bundle: Path, *, accounts: range = range(200000, 400000)
) -> None:
    """Only the local launcher chooses this profile; never negotiate over the wire."""
    global RESTRICTED, POOL, TEMPLATE, FIRST_UID, LIMIT_UID
    if RESTRICTED or not base.is_absolute() or not bundle.is_absolute():
        raise ValueError("expected absolute restricted paths")
    template = bundle / "rootfs"
    for path in (*reversed(base.parents), base, *reversed(bundle.parents), bundle, template):
        info = path.lstat()
        if (
            path.resolve(strict=True) != path
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o6022
        ):
            raise PermissionError("untrusted restricted directory")
    _check(base, 0, 0, stat.S_IFDIR | 0o755)
    if base.is_relative_to(bundle) or bundle.is_relative_to(base):
        raise ValueError("overlapping root and account pool")
    for name in ("state", "grants", "tmp"):
        folder = template / name
        if not stat.S_ISDIR(folder.lstat().st_mode) or any(folder.iterdir()):
            raise PermissionError("nonempty or missing service mountpoint")
    for name in ("lane-connect.so", "python/bin/python3.12", "service.py"):
        path = template / name
        if path.resolve(strict=True) != path or not path.is_file():
            raise PermissionError("missing restricted runtime")
    FIRST_UID, LIMIT_UID = accounts.start, accounts.stop
    POOL, TEMPLATE, RESTRICTED = base / "pool", template, True


def check_supervisor() -> None:
    status = _status()
    if not (
        os.uname().machine in (("x86_64", "aarch64") if RESTRICTED else ("x86_64",))
        and os.getresuid() == (0, 0, 0)
        and os.getresgid() == (0, 0, 0)
        and all(int(status[k], 16) == CAPS for k in ("CapPrm", "CapEff", "CapBnd"))
        and all(int(status[k], 16) == 0 for k in ("CapInh", "CapAmb"))
        and int(status["NoNewPrivs"]) == 1
        and int(status["Seccomp"]) == 2
        and int(status["Threads"]) == 1
        and (RESTRICTED or os.statvfs("/").f_flag & os.ST_RDONLY)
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


def check_service_profile() -> None:
    """Check kernel features with the same reduced identity and filter, before any lease."""
    check_supervisor()
    os.close(os.pidfd_open(os.getpid()))
    libc = C.CDLL(None, use_errno=True)
    lib = _libseccomp()
    pid = os.fork()
    if pid:
        if os.waitpid(pid, 0) != (pid, 0):
            raise RuntimeError("service isolation unavailable")
        return
    try:
        if libc.close_range(3, C.c_uint(-1), 0):
            os._exit(121)
        os.chroot(TEMPLATE)
        os.chdir("/")
        os.setgroups([])
        os.setresgid(FIRST_UID, FIRST_UID, FIRST_UID)
        os.setresuid(FIRST_UID, FIRST_UID, FIRST_UID)
        if not RESTRICTED:
            _landlock_service(libc)
        _filter(lib, service=True)
        if RESTRICTED:
            for call in (libc.bind, libc.connect, libc.sendmsg, libc.recvmsg):
                if call(-1, None, 0) != -1 or C.get_errno() != errno.EPERM:
                    os._exit(125)
        one, two = socket.socketpair()
        one.close()
        two.close()
        os._exit(0)
    except BaseException:
        os._exit(123)


def allocate() -> int:
    return _allocate(service=False)


def allocate_service() -> int:
    return _allocate(service=True)


def _allocate(*, service: bool) -> int:
    """Fresh local identity only; never reclaim or adopt. Directory is its reservation."""
    check_supervisor()
    fd = os.open(POOL, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        ids = []
        for name in os.listdir(fd):
            if name == ".claims":
                _check(POOL / name, 0, 0, stat.S_IFDIR | 0o700)
                continue
            n = int(name)
            if n < FIRST_UID or str(n) != name:
                raise ValueError("unknown allocation in pool")
            ids.append(n)
        uid = max(ids, default=FIRST_UID - 1) + 1
        if RESTRICTED and uid >= LIMIT_UID:
            raise ValueError("restricted lane ID space exhausted")
        # OS uid_map, inode and byte budgets are real limits. No configured slot count.
        root = POOL / str(uid)
        root.mkdir(mode=0o755)
        # Any interruption leaves the ID reserved. No adoption, repair or recursive delete.
        shutil.copytree(TEMPLATE, root, dirs_exist_ok=True)
        if service:
            if RESTRICTED:
                # Native template is 0700. The parent pool stays root-only.
                root.chmod(0o755)
            # A supervisor without DAC_OVERRIDE needs search (not list) access to
            # connect to tenant sockets. Only root can traverse /pool itself.
            for name, owner, mode in (("state", uid, 0o711), ("grants", 0, 0o710)):
                folder = root / name
                folder.mkdir(mode=0o700, exist_ok=RESTRICTED)
                folder.chmod(mode)
                os.chown(folder, owner, uid)
        else:
            os.chown(root / "work", uid, uid)
        os.fsync(fd)
        return uid
    finally:
        os.close(fd)


_GRANT_NAMES = {".s.PGSQL.5432", "broker.sock", "model.sock"}
_SERVICE_NAMES = set(LISTENERS)


def _root(uid: int) -> Path:
    check_supervisor()
    if type(uid) is not int or uid < FIRST_UID or uid >= (LIMIT_UID if RESTRICTED else 2**32 - 1):
        raise ValueError("invalid lane ID")
    root = POOL / str(uid)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_mode & 0o022
        or root.resolve(strict=True) != root
    ):
        raise ValueError("untrusted lane root")
    return root


def _check(path: Path, owner: int, group: int, mode: int) -> None:
    info = path.lstat()
    if (info.st_uid, info.st_gid, info.st_mode) != (owner, group, mode) or (
        not stat.S_ISDIR(mode) and info.st_nlink != 1
    ):
        raise PermissionError("invalid lane resource")


def _service_root(uid: int) -> Path:
    root = _root(uid)
    _check(root / "grants", 0, uid, stat.S_IFDIR | 0o710)
    _check(root / "state", uid, uid, stat.S_IFDIR | 0o711)
    return root


def install_lane(uid: int, document: bytes) -> None:
    """The trusted caller supplies the validated, lane-specific document exactly once."""
    if type(document) is not bytes or not 0 < len(document) <= 65536:
        raise ValueError("invalid service document size")
    directory = _service_root(uid) / "grants"
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        out = os.open(
            "lane.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd
        )
        with os.fdopen(out, "wb") as f:
            f.write(document)
            f.flush()
            os.fchown(out, 0, uid)
            os.fchmod(out, 0o440)
            os.fsync(out)
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_lane(uid: int, document: bytes) -> None:
    grant = _service_root(uid) / "grants/lane.json"
    _check(grant, 0, uid, stat.S_IFREG | 0o440)
    if not 0 < grant.stat().st_size <= 65536 or not secrets.compare_digest(
        grant.read_bytes(), document
    ):
        raise PermissionError("changed lane document")


def grant_listener(uid: int, name: str) -> socket.socket:
    """Bind an exclusive trusted listener. Caller verifies each accepted peer before use."""
    if name not in _GRANT_NAMES:
        raise ValueError("invalid grant name")
    path = _service_root(uid) / "grants" / name
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(path))
        path.chmod(0o620)
        os.chown(path, 0, uid)
        _check(path, 0, uid, stat.S_IFSOCK | 0o620)
        sock.listen(32)
        return sock
    except BaseException:
        sock.close()
        raise


def require_peer(conn: socket.socket, pid: int, uid: int) -> None:
    if (
        type(pid) is not int
        or pid <= 0
        or type(uid) is not int
        or uid < FIRST_UID
        or conn.family != socket.AF_UNIX
        or conn.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM
    ):
        raise PermissionError("expected local stream")
    peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    if struct.unpack("=iII", peer) != (pid, uid, uid):
        raise PermissionError("unexpected service peer")


def connect_service(uid: int, pid: int, name: str, timeout: float = 3.0) -> socket.socket:
    """Pin the tenant-writable socket leaf, then authenticate before sending credentials."""
    if name not in _SERVICE_NAMES:
        raise ValueError("invalid service name")
    path = _service_root(uid) / "state" / name
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) != (
            uid,
            uid,
            stat.S_IFSOCK | 0o606,
            1,
        ):
            raise PermissionError("invalid service listener")
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(timeout)
            conn.connect(f"/proc/self/fd/{fd}")
            require_peer(conn, pid, uid)
            return conn
        except BaseException:
            conn.close()
            raise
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


def _landlock_service(libc) -> None:
    # Linux x86-64: distinct scope on every launch. A chroot alone would still expose
    # abstract AF_UNIX sockets in the supervisor's shared network namespace.
    syscall = libc.syscall
    syscall.restype = C.c_long
    create_ruleset, restrict_self = 444, 446
    if syscall(create_ruleset, None, 0, 1) < 6:  # LANDLOCK_CREATE_RULESET_VERSION
        raise RuntimeError("service requires Landlock ABI 6")
    # struct landlock_ruleset_attr: handled_access_fs, handled_access_net, scoped.
    # LANDLOCK_SCOPE_ABSTRACT_UNIX_SOCKET | LANDLOCK_SCOPE_SIGNAL
    rules = (C.c_uint64 * 3)(0, 0, 3)
    fd = syscall(create_ruleset, C.byref(rules), C.sizeof(rules), 0)
    if fd < 0:
        raise RuntimeError("cannot create service scope")
    try:
        if syscall(restrict_self, fd, 0) != 0:
            raise RuntimeError("cannot restrict service scope")
    finally:
        os.close(fd)


# fmt: off
_SERVICE_ALLOW = (
    "readv", "writev", "pwrite64", "ftruncate", "fsync", "fdatasync", "fallocate", "flock",
    "unlink", "unlinkat", "rmdir", "rename", "renameat", "renameat2", "fchmod", "chmod",
    "fchmodat", "fstatfs", "statfs", "dup", "dup2", "dup3", "pipe2", "pipe", "fchdir",
    "epoll_create1", "epoll_ctl", "epoll_wait", "epoll_pwait", "poll", "ppoll", "select",
    "pselect6", "eventfd2", "sched_yield", "getrusage", "getcpu", "restart_syscall",
    "getppid", "getpgid", "getpgrp", "uname", "umask", "sysinfo", "clock_getres",
    "bind", "connect", "listen", "accept4", "accept", "getsockname", "getpeername",
    "shutdown", "recvfrom", "sendto", "getsockopt", "setsockopt",
)
# fmt: on


def _service_rules(lib, ctx) -> None:
    allow, eq = 0x7FFF0000, 4

    def rule(name, action, *tests):
        nr = lib.seccomp_syscall_resolve_name(name.encode())
        values = (_Compare * len(tests))(*tests)
        if nr < 0 or lib.seccomp_rule_add_array(ctx, action, nr, len(tests), values):
            raise RuntimeError("unsupported service syscall")

    for name in ("socket", "socketpair"):
        for flags in (
            0,
            socket.SOCK_CLOEXEC,
            socket.SOCK_NONBLOCK,
            socket.SOCK_CLOEXEC | socket.SOCK_NONBLOCK,
        ):
            rule(
                name,
                allow,
                _Compare(0, eq, socket.AF_UNIX, 0),
                _Compare(1, eq, socket.SOCK_STREAM | flags, 0),
                _Compare(2, eq, 0, 0),
            )
    if RESTRICTED:
        # Only daemon-to-worker rights on the dedicated lease channel. No sendmsg.
        rule("recvmsg", allow, _Compare(0, eq, 3, 0))
        rule("sendto", allow, _Compare(4, eq, 0, 0), _Compare(5, eq, 0, 0))
    # glibc NPTL on x86-64 and arm64; no pointer-based clone3, process creation or namespace flags.
    rule("clone3", 0x00050000 | errno.ENOSYS)
    rule("clone", allow, _Compare(0, eq, 0x3D0F00, 0))
    rule("prlimit64", allow, _Compare(0, eq, 0, 0), _Compare(2, eq, 0, 0))
    for request in (0x541B, 0x5421):  # FIONREAD and FIONBIO
        rule("ioctl", allow, _Compare(1, eq, request, 0))
    for cmd in (
        fcntl.F_SETFL,
        fcntl.F_SETLK,
        fcntl.F_GETLK,
        fcntl.F_SETLKW,
        fcntl.F_DUPFD,
        fcntl.F_DUPFD_CLOEXEC,
    ):
        rule("fcntl", allow, _Compare(1, eq, cmd, 0))


def _allowed(service: bool) -> tuple[str, ...]:
    calls = ALLOW + (_SERVICE_ALLOW if service else ())
    if not RESTRICTED:
        return calls
    if not service:
        raise ValueError("restricted mode requires service leases")
    denied = {"connect", "bind", "sendto"}
    if os.uname().machine == "aarch64":
        denied.update(
            (
                "readlink",
                "access",
                "mkdir",
                "arch_prctl",
                "unlink",
                "rmdir",
                "rename",
                "chmod",
                "dup2",
                "pipe",
                "epoll_wait",
                "poll",
                "select",
                "getpgrp",
            )
        )
    else:
        calls += ("stat", "lstat")
    return tuple(call for call in calls if call not in denied)


def _filter(lib, *, service: bool) -> None:
    # Native ABI only; libseccomp rejects other architectures. Never permit process
    # creation, sendmsg/SCM_RIGHTS, io_uring, capset, ptrace, prctl or set*id.
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)  # SCMP_ACT_ERRNO
    if not ctx:
        raise RuntimeError("seccomp_init")
    try:
        if service:
            _service_rules(lib, ctx)
        for name in _allowed(service):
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
    root = _root(uid)
    work = (root / "work").lstat()
    if (work.st_uid, work.st_gid, work.st_mode) != (uid, uid, stat.S_IFDIR | 0o700):
        raise ValueError("incomplete lane")
    return _spawn(uid, root, service=False)


def check_publication(principal: object, profile: object) -> tuple[str, str]:
    # Keep the privileged supervisor stdlib-only. Mirror is_id and NATIVE_PROFILE,
    # not the service's argument parser or any caller-provided command line.
    if (
        type(principal) is not str
        or type(profile) is not str
        or not re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", principal
        )
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", profile)
    ):
        raise ValueError("invalid publication policy")
    return principal, profile


def _service_argv(publication: tuple[str, str] | None) -> list[str]:
    binary = "/python/bin/python3.12" if RESTRICTED else "/usr/local/bin/python3.12"
    argv = [binary, "-IB", "/service.py"]
    if publication is not None:
        if type(publication) is not tuple or len(publication) != 2:
            raise ValueError("invalid publication policy")
        argv.extend(["--publication", *check_publication(*publication)])
    return argv


def spawn_service(
    uid: int, *, publication: tuple[str, str] | None = None, model_port: bool = False
) -> tuple[int, socket.socket]:
    """Launch with exactly this lease's grants, not stale or merely supported ones."""
    root = _service_root(uid)
    _check(root / "grants/lane.json", 0, uid, stat.S_IFREG | 0o440)
    for name in _GRANT_NAMES:
        path = root / "grants" / name
        if RESTRICTED or (name == "model.sock" and not model_port):
            if os.path.lexists(path):
                raise PermissionError("unexpected grant endpoint")
            continue
        _check(path, 0, uid, stat.S_IFSOCK | 0o620)
    for name in _SERVICE_NAMES:
        if os.path.lexists(root / "state" / name):
            raise ValueError("existing service socket requires reconciliation")
    return _spawn(uid, root, service=True, publication=publication, model_port=model_port)


def _prebind() -> None:
    # One fixed inode per server. Do not listen until the actual service is ready.
    for fd, name in enumerate(LISTENERS, 4):
        path = Path("/state") / name
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            if listener.fileno() != fd:
                raise RuntimeError("unexpected inherited service descriptor")
            listener.bind(str(path))
            path.chmod(0o606)
            os.set_inheritable(fd, True)
            listener.detach()


def _spawn(
    uid: int,
    root: Path,
    *,
    service: bool,
    publication: tuple[str, str] | None = None,
    model_port: bool = False,
) -> tuple[int, socket.socket]:
    if not service and publication is not None:
        raise ValueError("publication requires a service")
    argv = _service_argv(publication) if service else []
    parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    parent.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
    libc = C.CDLL(None, use_errno=True)
    lib = _libseccomp()
    supervisor_pid = os.getpid()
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
        os.chdir("/state" if service else "/work")
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if service:
            # Set only after dropping IDs (a credential change clears PDEATHSIG).
            # A parent lost before this call is detected separately. Workers cannot
            # clear this setting later because the final policy denies prctl.
            if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != supervisor_pid:
                os._exit(124)
            if RESTRICTED:
                _prebind()
            else:
                _landlock_service(libc)
        _filter(lib, service=service)
        binary = "/usr/local/bin/python3.12"
        if service:
            env = {"LANG": "C.UTF-8", "HOME": "/state", "TMPDIR": "/state"}
            if RESTRICTED:
                env["LD_PRELOAD"] = "/lane-connect.so"
                env["EAR_PREBOUND"] = "model" if model_port else "plain"
            os.execve(argv[0], argv, env)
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
