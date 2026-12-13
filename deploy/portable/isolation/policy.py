"""Private native Linux syscall profile for a namespace-confined portable worker."""

from __future__ import annotations

import ctypes as c
import errno
import os
import socket
from contextlib import contextmanager

# One native ABI only. libseccomp enforces architecture checks (including x32).
# Filesystem calls below are safe ONLY inside the private mount namespace.
_X86_64 = 0xC000003E
_AARCH64 = 0xC00000B7
_COMMON = """
read write readv writev pread64 pwrite64 lseek openat close close_range fstat
newfstatat statx statfs fstatfs faccessat faccessat2 getcwd chdir fchdir readlinkat
getdents64 mkdirat unlinkat renameat renameat2 symlinkat linkat fchmod fchmodat
truncate ftruncate fsync fdatasync fallocate umask flock fcntl dup dup3 pipe2 ppoll
pselect6 epoll_create1 epoll_ctl epoll_pwait eventfd2 mmap mprotect munmap mremap madvise
brk getrandom
set_tid_address set_robust_list rseq futex rt_sigaction rt_sigprocmask rt_sigreturn sigaltstack
rt_sigsuspend restart_syscall nanosleep clock_nanosleep clock_gettime clock_getres gettimeofday
times getrusage getrlimit sched_yield sched_getaffinity uname sysinfo getpid getppid gettid
getuid geteuid getgid getegid getgroups getresuid getresgid getpgid getcpu
execve exit exit_group wait4 waitid bind connect listen accept accept4 getsockname getpeername
shutdown recvfrom sendto getsockopt setsockopt
""".split()  # noqa: SIM905 - keep this ABI allowlist compact for review.
# Linux arm64 has only the newer *at, dup3, pipe2, ppoll etc. entry points.
# Never skip arbitrary unresolved names: missing required calls are a build error.
_X86_ONLY = """
open stat lstat access readlink mkdir rmdir unlink rename symlink link chmod dup2 pipe
poll select epoll_create epoll_wait arch_prctl time getpgrp
""".split()  # noqa: SIM905


def _basic(arch: int) -> tuple[str, ...]:
    if arch == _X86_64:
        return (*_COMMON, *_X86_ONLY)
    if arch == _AARCH64:
        return tuple(_COMMON)
    raise RuntimeError("worker policy requires native Linux x86-64 or AArch64")


class _Match(c.Structure):
    _fields_ = [("arg", c.c_uint), ("op", c.c_uint), ("a", c.c_uint64), ("b", c.c_uint64)]


def _library():
    lib = c.CDLL("libseccomp.so.2")
    ptr, uint = c.c_void_p, c.c_uint32
    for fn, returns, args in (
        ("seccomp_arch_native", uint, []),
        ("seccomp_init", ptr, [uint]),
        ("seccomp_release", None, [ptr]),
        ("seccomp_syscall_resolve_name", c.c_int, [c.c_char_p]),
        ("seccomp_rule_add_array", c.c_int, [ptr, uint, c.c_int, uint, c.POINTER(_Match)]),
        ("seccomp_export_bpf", c.c_int, [ptr, c.c_int]),
    ):
        f = getattr(lib, fn)
        f.restype, f.argtypes = returns, args
    return lib


@contextmanager
def filter_fd():
    """Yield a seekable BPF program. Unknown architectures or policies never fall back."""
    lib = _library()
    basic = _basic(lib.seccomp_arch_native())
    allow = 0x7FFF0000
    ctx = lib.seccomp_init(0x00050000 | errno.EPERM)
    if not ctx:
        raise RuntimeError("cannot allocate worker policy")

    def rule(name, action=allow, *matches):
        nr = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
        arr = (_Match * len(matches))(*matches)
        if nr < 0 or lib.seccomp_rule_add_array(ctx, action, nr, len(matches), arr) != 0:
            raise RuntimeError(f"cannot compile worker policy for {name}")

    try:
        for name in basic:
            rule(name)
        for name in ("socket", "socketpair"):
            rule(name, allow, _Match(0, 4, socket.AF_UNIX, 0))  # SCMP_CMP_EQ
        # CPython uses FIOCLEX when opening the service script (unlike -c). Only
        # permit close-on-exec, FIONREAD and FIONBIO, not TTY or device controls.
        for request in (0x5451, 0x541B, 0x5421):
            rule("ioctl", allow, _Match(1, 4, request, 0))
        rule("prlimit64", allow, _Match(0, 4, 0, 0), _Match(2, 4, 0, 0))
        # glibc pthread_create: clone flags in arg0 on both ABIs; no fork or namespaces.
        rule("clone3", 0x00050000 | errno.ENOSYS)
        rule("clone", allow, _Match(0, 4, 0x3D0F00, 0))
        fd = os.memfd_create("ear-worker-seccomp", os.MFD_CLOEXEC)
        try:
            if lib.seccomp_export_bpf(ctx, fd) != 0:
                raise RuntimeError("cannot export worker policy")
            os.lseek(fd, 0, os.SEEK_SET)
            yield fd
        finally:
            os.close(fd)
    finally:
        lib.seccomp_release(ctx)
