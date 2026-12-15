"""Trusted device manager in a proc-free chroot. Never used for account workers."""

from __future__ import annotations

import ctypes as c
import errno
import fcntl
import http.client
import json
import os
import signal
import socket
import struct
import sys
import threading
from pathlib import Path

from ear_instance import installed

PROFILE = installed()
ROOT = Path("/state/data/devices")
CONFIG = ROOT / "control/worker.json"
LIBC = c.CDLL(None, use_errno=True)


def check(ok):
    if not ok:
        raise PermissionError("device protection unavailable")


def probe(pid: int) -> bool:
    from ear_api.private_settings import PrivateSettingsFile

    with PrivateSettingsFile(CONFIG, 4096, "device_module_unavailable").locked(write=False) as fd:
        value = PrivateSettingsFile(CONFIG, 4096, "device_module_unavailable").read(fd)
    token = json.loads(value or b"{}")["bearer"]
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        try:
            sock.connect(str(ROOT / "rpc/device.sock"))
        except (FileNotFoundError, ConnectionRefusedError):
            # The first probe runs immediately after spawn. A missing or not-yet-
            # listening socket is pending, not an invalid activation: raising here
            # would cause the supervisor to terminate the child before it binds.
            return False
        check(
            struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            == (pid, PROFILE.user, PROFILE.device_group)
        )
        sock.sendall(
            (
                "POST /device-rpc/v1/ready HTTP/1.1\r\nHost: ear-device-exchange.local\r\n"
                f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
                "Content-Length: 2\r\nConnection: close\r\n\r\n{}"
            ).encode("ascii")
        )
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            return response.status == 200 and json.loads(response.read(128)) == {"ready": True}


def filesystem():
    # ABI 1 restricts opens and creation/removal. The syscall policy below
    # separately excludes truncate(path), O_RDONLY|O_TRUNC and metadata writes.
    check(LIBC.syscall(444, None, 0, 1) >= 1)
    handled = c.c_uint64((1 << 13) - 1)
    rules = LIBC.syscall(444, c.byref(handled), 8, 0)
    check(rules >= 0)
    try:
        for folder, rights in [
            (Path("/"), 12),
            *(
                (ROOT / name, 12 | 2 | 16 | 32 | 128 | 256 | 512)
                for name in ("rpc", "state", "materials")
            ),
        ]:
            fd = os.open(folder, os.O_PATH | os.O_NOFOLLOW | os.O_DIRECTORY)
            try:
                check(LIBC.syscall(445, rules, 1, struct.pack("=Qi", rights, fd), 0) == 0)
            finally:
                os.close(fd)
        check(LIBC.syscall(446, rules, 0) == 0)
    finally:
        os.close(rules)


class Match(c.Structure):
    _fields_ = [("arg", c.c_uint), ("op", c.c_uint), ("a", c.c_uint64), ("b", c.c_uint64)]


def network_worker_filter():
    lib = c.CDLL("/python/lib/libseccomp.so.2")
    lib.seccomp_init.restype = c.c_void_p
    lib.seccomp_rule_add_array.argtypes = [
        c.c_void_p,
        c.c_uint32,
        c.c_int,
        c.c_uint,
        c.POINTER(Match),
    ]
    lib.seccomp_load.argtypes = [c.c_void_p]
    lib.seccomp_release.argtypes = [c.c_void_p]
    ctx = lib.seccomp_init(0x50000 | errno.EPERM)
    check(ctx)

    def allow(name, *matches, action=0x7FFF0000):
        number = lib.seccomp_syscall_resolve_name(name.encode())
        check(
            number >= 0
            and lib.seccomp_rule_add_array(
                ctx, action, number, len(matches), (Match * len(matches))(*matches)
            )
            == 0
        )

    try:
        # Data transfer over IP is the purpose of this worker. No process
        # creation, signalling, prctl, filesystem metadata changes or exec.
        common = """read write readv writev pread64 pwrite64 close close_range lseek fstat
          newfstatat statx
          faccessat faccessat2 getdents64 readlinkat getcwd mkdirat unlinkat renameat renameat2
          ftruncate fsync fdatasync fallocate flock dup dup3 pipe2 ppoll pselect6 epoll_create1
          epoll_ctl epoll_pwait eventfd2 mmap mprotect munmap mremap madvise brk getrandom
          set_tid_address set_robust_list rseq futex rt_sigaction rt_sigprocmask rt_sigreturn
          sigaltstack restart_syscall nanosleep clock_nanosleep clock_gettime clock_getres
          gettimeofday times getrusage getrlimit sched_yield sched_getaffinity uname sysinfo
          getpid getppid gettid getuid geteuid getgid getegid getgroups getresuid getresgid
          getpgid getcpu exit exit_group bind listen accept accept4 connect shutdown getsockname
          getpeername getsockopt setsockopt recvfrom recvmsg recvmmsg sendto sendmsg sendmmsg
          umask statfs fstatfs listxattr llistxattr getxattr lgetxattr"""
        if os.uname().machine == "x86_64":
            common += " stat lstat access readlink mkdir unlink rmdir rename dup2 pipe"
            common += " poll select epoll_wait arch_prctl time getpgrp"
        for name in common.split():
            allow(name)
        for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6):
            allow("socket", Match(0, 4, family, 0))
        allow("socketpair", Match(0, 4, socket.AF_UNIX, 0))
        allow("openat", Match(2, 7, os.O_TRUNC, 0))
        for mode in (os.O_WRONLY, os.O_RDWR):
            allow("openat", Match(2, 7, os.O_TRUNC | os.O_ACCMODE, os.O_TRUNC | mode))
        allow("clone3", action=0x50000 | errno.ENOSYS)
        allow("clone", Match(0, 4, 0x3D0F00, 0))
        allow("prlimit64", Match(0, 4, 0, 0), Match(2, 4, 0, 0))
        for command in (
            fcntl.F_GETFD,
            fcntl.F_SETFD,
            fcntl.F_GETFL,
            fcntl.F_SETFL,
            fcntl.F_GETLK,
            fcntl.F_SETLK,
            fcntl.F_SETLKW,
            fcntl.F_DUPFD,
            fcntl.F_DUPFD_CLOEXEC,
        ):
            allow("fcntl", Match(1, 4, command, 0))
        for command in (0x5451, 0x541B, 0x5421):
            allow("ioctl", Match(1, 4, command, 0))
        check(lib.seccomp_load(ctx) == 0)
    finally:
        lib.seccomp_release(ctx)


def main():
    check(
        os.getresuid() == (PROFILE.user,) * 3
        and os.getresgid() == (PROFILE.device_group,) * 3
        and not os.getgroups()
        and not Path("/proc").exists()
    )
    check(LIBC.prctl(39, 0, 0, 0, 0) == 1)
    if sys.argv[1:] == ["worker"]:
        check(LIBC.prctl(1, signal.SIGKILL, 0, 0, 0) == 0 and os.getppid() > 1)
        filesystem()
        network_worker_filter()
        from ear_device_exchange.worker import run

        run(str(CONFIG), jailed=True, jail_uid=PROFILE.user)
        return
    check(len(sys.argv) == 1)
    from ear_device_exchange.runtime import supervise

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    supervise(stop, native=False, jail_probe=probe)


if __name__ == "__main__":
    main()
