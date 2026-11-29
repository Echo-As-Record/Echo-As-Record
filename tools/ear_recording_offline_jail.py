"""Internal Linux/x86-64 child entry. Never used to parse RPC requests.

The rootless container owns the external boundary. Add Landlock to keep media
and model children from unlinking/rebinding the shared transport or planting
state for another request. Only this invocation's private tmpfs subtree and
GPU/standard character devices are writable. No privileges are retained.
"""

import ctypes
import os
import resource
import sys

# Linux x86_64 UAPI. ABI 6 adds signal and abstract Unix-socket scopes.
_CREATE, _ADD, _RESTRICT = 444, 445, 446
_WRITE, _TRUNCATE = 1 << 1, 1 << 14
_MUTATE = sum(1 << bit for bit in range(4, 15)) | _WRITE
_DEVICES = ("/dev/null", "/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm")


class _Rules(ctypes.Structure):
    _fields_ = [("fs", ctypes.c_uint64), ("net", ctypes.c_uint64), ("scope", ctypes.c_uint64)]


class _Path(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("fd", ctypes.c_int32)]


def isolate(scratch: str) -> None:
    if os.uname().machine != "x86_64":
        raise OSError("unsupported offline runtime architecture")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    def check(value: int) -> int:
        if value < 0:
            raise OSError(ctypes.get_errno(), "landlock")
        return value

    if check(libc.syscall(_CREATE, None, 0, 1)) < 6:
        raise OSError("unsupported Landlock ABI")
    # Deny TCP even on loopback. Network namespace remains the no-egress boundary.
    rules = _Rules(_MUTATE, 3, 3)
    fd = check(libc.syscall(_CREATE, ctypes.byref(rules), ctypes.sizeof(rules), 0))
    try:
        for path, access in ((scratch, _MUTATE), *((p, _WRITE | _TRUNCATE) for p in _DEVICES)):
            try:
                target = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                if path != scratch and path != "/dev/null":
                    continue
                raise
            try:
                attr = _Path(access, target)
                check(libc.syscall(_ADD, fd, 1, ctypes.byref(attr), 0))
            finally:
                os.close(target)
        check(libc.prctl(38, 1, 0, 0, 0))  # no_new_privs, including local tests
        check(libc.syscall(_RESTRICT, fd, 0))
    finally:
        os.close(fd)


def deny_connect() -> None:
    # No child initiates connections, even to a path-based Unix socket. The
    # container drops capabilities, keeps default seccomp, and has no network;
    # this inherited filter also prevents the child dialing its own listener.
    # libseccomp resolves the native and alternate ABI syscall numbers safely.
    seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    seccomp.seccomp_init.argtypes = (ctypes.c_uint32,)
    seccomp.seccomp_init.restype = ctypes.c_void_p
    seccomp.seccomp_rule_add.argtypes = (
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
    )
    seccomp.seccomp_syscall_resolve_name.argtypes = (ctypes.c_char_p,)
    seccomp.seccomp_load.argtypes = (ctypes.c_void_p,)
    seccomp.seccomp_release.argtypes = (ctypes.c_void_p,)
    ctx = seccomp.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW; additive filter
    if not ctx:
        raise OSError("seccomp")
    try:
        for name in (
            b"connect",
            b"bind",
            b"io_uring_setup",
            b"io_uring_enter",
            b"io_uring_register",
        ):
            nr = seccomp.seccomp_syscall_resolve_name(name)
            if nr < 0 or seccomp.seccomp_rule_add(ctx, 0x00050001, nr, 0) != 0:  # EPERM
                raise OSError("seccomp")
        if seccomp.seccomp_load(ctx) != 0:
            raise OSError("seccomp")
    finally:
        seccomp.seccomp_release(ctx)


def main() -> None:
    try:
        scratch = os.getcwd()
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        isolate(scratch)
        deny_connect()
        os.execve(sys.argv[1], sys.argv[1:], {"TMPDIR": scratch})
    except (IndexError, OSError, ValueError):
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
