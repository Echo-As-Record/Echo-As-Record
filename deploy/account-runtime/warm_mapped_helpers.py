"""Single-use private stdio warmup, only for the six reviewed global mapped helpers.

Each reservation is a real stock launcher with a fresh PID/mount namespace, private
/tmp and a new interpreter. The import-only parent never reads a request or invokes
user code; one fork consumes exactly one ordinary request and the entire namespace
is joined. The pool owns no service sockets and stores no request bytes or replies.
Fresh serial runtime opt-in only; caller remains responsible for its normal API,
session, account, claim and admission checks. A failed handoff is NOT replayable.
"""

from __future__ import annotations

import hashlib
import importlib
import io
import os
import select
import signal
import stat
import struct
import subprocess
import sys
import threading
import time
from contextvars import ContextVar, Token
from pathlib import Path

active_pool: ContextVar[WarmPool | None] = ContextVar("ear_warm_helpers", default=None)
_CONFIG = "/ear-c32/api-config/api.json"
_PREFIX = "/opt/ear-c32/"
# A small pool reserves only the first N selectors. Never admit arbitrary argv.
_SELECTORS = (
    ("directory", ()),
    ("layout", ("verify", _CONFIG)),
    ("service_verify", ()),
    ("layout", ("prepare", _CONFIG)),
    ("layout", ("publish", _CONFIG)),
    ("service_prepare", ()),
)
_ROOTS = ("/usr", "/opt", "/etc")
_PROOF = "EAR_FIXED_HELPER_PROOF"


def _need(ok):
    if not ok:
        raise ValueError("warm mapped helper unavailable")


def _root_ids(root):
    return b"".join(
        struct.pack("!QQ", s.st_dev, s.st_ino)
        for s in ((root / name.lstrip("/")).stat(follow_symlinks=False) for name in _ROOTS)
    )


def worker_entry(main, imports=()):
    """Optional NUL prelude (never valid stock JSON). All ordinary bytes stay untouched."""
    # Only the stock mapped launcher supplies this binding. Non-mapped deployments
    # (including Docker's script-only directory bind) use the original main directly.
    signal.signal(signal.SIGALRM, lambda *_: os._exit(1))
    signal.alarm(5)
    try:
        reader = sys.stdin.buffer
        if not isinstance(reader, io.BufferedReader) or reader.peek(1)[:1] != b"\0":
            return main()
        _need(sys.stdin.buffer.read(1) == b"\0")
        proof = bytes.fromhex(os.environ.pop(_PROOF))
        _need(len(proof) == 32)
        for module in imports:
            importlib.import_module(module)
        # No secret, state snapshot or permission cached. Host does not send a
        # single request byte until this generational proof has been checked.
        _need(os.write(1, proof + _root_ids(Path("/"))) == 80)
        signal.alarm(0)
        go = os.read(0, 1)  # exactly one control byte, never buffer payload in parent
        if not go:
            return 0
        _need(go == b"G" and len(os.listdir("/proc/self/task")) == 1)
        child = os.fork()
        if child == 0:
            try:
                status = main()  # original per-operation alarm, exact argv and schema
                sys.stdout.flush()
                os._exit(status)
            except BaseException:
                os._exit(1)
        os.close(0)
        os.close(1)
        return int(os.waitpid(child, 0)[1] != 0)
    except Exception:
        return 1
    finally:
        signal.alarm(0)


def _read(fd, length, deadline, *, eof):
    buf = bytearray()
    while eof or len(buf) != length:
        _need(select.select([fd], [], [], max(0, deadline - time.monotonic()))[0])
        part = os.read(fd, min(65536, length + int(eof) - len(buf)))
        _need(time.monotonic() <= deadline)
        if not part:
            _need(eof)
            break
        buf.extend(part)
        _need(len(buf) <= length)
    return bytes(buf)


def _code_id(path):
    s = path.stat(follow_symlinks=False)
    _need(stat.S_ISREG(s.st_mode) and not s.st_mode & 0o022)
    return s.st_dev, s.st_ino, s.st_mode, s.st_uid, s.st_gid, s.st_size, s.st_ctime_ns


def _snapshot(path, config, spec):
    import octopus_mapped_launcher as launch

    _need(launch.load_assembly(path) == config)
    _need(os.getresuid() == (launch.HOST_ID,) * 3 and os.getresgid() == (launch.HOST_ID,) * 3)
    _need(
        config.host_script == str(Path(launch.__file__).resolve())
        and config.host_python == sys.executable
    )
    launch._check_network(config)
    roots = [Path(config.rootfs), *(Path(b.source) for b in spec.binds)]
    stamp = []
    for root, pin in zip(roots, [config.rootfs_pin, *(b.pin for b in spec.binds)], strict=True):
        # Pure host-side open. A deployment whose source is not traversable by
        # the ordinary host UID cannot opt in; never use sudo or relax permissions.
        with launch._open_chain(str(root)) as fd:
            pin.check(os.fstat(fd))
            mid = tuple(
                s
                for s in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
                if s.startswith("mnt_id:")
            )
            _need(len(mid) == 1)
            stamp.append(mid)
    # Include exact mount identity/options, reject nested mount substitutions.
    # A mount elsewhere (e.g. Docker starting a broker) doesn't invalidate a lease.
    topology = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        point = Path(line.split(" - ", 1)[0].split()[4])
        if any(point != root and point.is_relative_to(root) for root in roots):
            raise ValueError("nested helper source mount")
        if any(root.is_relative_to(point) for root in roots):
            topology.append(line)
    rootfs = roots[0]
    code = [Path(config.host_python).resolve(), Path(config.host_script), Path("/usr/bin/unshare")]
    for name in code:
        launch._check_host_code(str(name))
    files = [
        *code,
        rootfs / spec.entrypoint.lstrip("/"),
        rootfs / "opt/ear-c32/warm_mapped_helpers.py",
        Path(path),
    ]
    _need(all(p.is_dir() and not p.is_symlink() for p in (rootfs / s.lstrip("/") for s in _ROOTS)))
    return tuple(stamp), tuple(topology), tuple(map(_code_id, files)), _root_ids(rootfs)


def _allowed(spec):
    if (spec.operation, spec.extra_argv) not in _SELECTORS or spec.subject is not None:
        return False
    op = spec.operation
    if op == "directory":
        name, args, writable = (
            "managed_directory_worker",
            ("/ear-c32/directory/accounts.json",),
            {"directory"},
        )
        targets = {"directory"}
    elif op == "layout":
        name, args = "mapped_lane_layout", spec.extra_argv
        targets = {"directory", "api-config", "storage-sockets", "policy", "registry", "resources"}
        # Some stock API views additionally pin the original API-run directory.
        # Its optional presence never permits a write bind or a different target.
        if any(b.target == "/ear-c32/api-run" for b in spec.binds):
            targets.add("api-run")
        writable = {"directory", "registry", "resources"}
    else:
        name, args = "octopus_mapped_worker", ()
        targets = {"directory", "policy", "registry", "resources"}
        writable = {"resources"} if op == "service_prepare" else set()
    return (
        spec.entrypoint == _PREFIX + name + ".py"
        and spec.arguments == args
        and {b.target: b.read_only for b in spec.binds}
        == {"/ear-c32/" + n: n not in writable for n in targets}
    )


class WarmPool:
    def __init__(self, assembly_path, *, max_idle=3):
        import octopus_mapped_launcher as launch

        _need(type(max_idle) is int and 1 <= max_idle <= len(_SELECTORS))
        self.path = assembly_path
        self.config = launch.load_assembly(assembly_path)
        self.specs = {}
        for op, args in _SELECTORS[:max_idle]:
            spec = self.config.select(op, extra_argv=args)
            _need(_allowed(spec))
            self.specs[launch.build_argv(assembly_path, op, extra_argv=args)] = spec
        self.idle = {}
        self.owner = None
        self.token: Token | None = None

    def supports(self, argv):
        return tuple(argv) in self.specs

    def _reserve(self, argv):
        spec = self.specs[argv]
        stamp = _snapshot(self.path, self.config, spec)
        proc = subprocess.Popen(
            argv,
            cwd="/",
            env={},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            close_fds=True,
            start_new_session=True,
        )
        self.idle[argv] = (stamp, proc)
        assert proc.stdin is not None
        _need(proc.stdin.write(b"\0") == 1)

    @staticmethod
    def _join(proc):
        proc.stdin.close()
        proc.stdout.close()
        return proc.wait()  # drain PID 1 and descendants; never kill or retry a write

    def __enter__(self):
        _need(self.token is None and active_pool.get() is None)
        self.owner = (os.getpid(), threading.get_ident())
        try:
            for argv in self.specs:
                self._reserve(argv)
            self.token = active_pool.set(self)
            return self
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.token is not None:
            active_pool.reset(self.token)
            self.token = None
        while self.idle:
            _, (_, proc) = self.idle.popitem()
            self._join(proc)
        self.owner = None

    def __exit__(self, *args):
        self.close()

    def exchange(self, argv, data, *, timeout, reply_limit, permit=None):
        _need(active_pool.get() is self and self.owner == (os.getpid(), threading.get_ident()))
        argv = tuple(argv)
        spec = self.specs[argv]
        _need(
            type(data) is bytes
            and 0 < len(data) <= 65536
            and 0 < reply_limit <= 65536
            and timeout > 0
        )
        if argv not in self.idle:
            self._reserve(argv)
        stamp, proc = self.idle.pop(argv)
        deadline = time.monotonic() + timeout
        try:
            fd = proc.stdout.fileno()
            proof = hashlib.sha256(repr((self.config, spec)).encode()).digest() + stamp[-1]
            _need(_read(fd, 80, deadline, eof=False) == proof)
            _need(_snapshot(self.path, self.config, spec) == stamp)
            _need(time.monotonic() < deadline and (permit is None or permit() is True))
            view = memoryview(b"G" + data)
            while view:
                n = proc.stdin.write(view)
                _need(n > 0)
                view = view[n:]
            proc.stdin.close()
            result = _read(fd, reply_limit, deadline, eof=True)
        finally:
            code = self._join(proc)
        _need(code == 0 and time.monotonic() <= deadline)
        _need(_snapshot(self.path, self.config, spec) == stamp)
        # Start next original launcher but do NOT wait for mounts/imports/ACK.
        # Reserving is speculative: an unrelated next-generation failure must not
        # turn an already-completed action into a spurious failed/duplicate call.
        try:
            self._reserve(argv)
        except (ValueError, OSError):
            if argv in self.idle:
                _, failed = self.idle.pop(argv)
                self._join(failed)
        return result
