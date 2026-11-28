#!/usr/bin/env python3
"""Host-only Module Center. Give only the authorized API a read-only bind of DIRECTORY.

Run ``ear_module_broker.py --directory PATH serve``. The host creates PATH's parent
(owner-only 0700); the broker creates PATH (0711) if absent. ``check-enabled`` takes
that same option and returns 0 only for valid, enabled LibreChat desired state.

Public read shape in PATH/module-center-state.json (0644; no confidential data):
    {"version":1,"results_enabled":true,"results_revision":1,
     "librechat":{"enabled":true,"revision":1,"trigger":"idle"}}
Only results_enabled is needed for API gating. Reopen the file for each read; it
is replaced atomically and must not be mounted by itself. The other fields are
broker-owned. Socket access confers both list and set: never mount it for plugins.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

SOCKET_NAME = "module-center.sock"
STATE_NAME = "module-center-state.json"
LOCK_NAME = ".module-center.lock"
STAGING_NAME = f".{STATE_NAME}.tmp"
UNIT = "ear-librechat-adapter.service"
MAX_BYTES = 4096  # Includes the newline on the socket.
MAX_REVISION = 2**53 - 1
FRAME_TIMEOUT = 1.0
POLL_INTERVAL = 1.0
HOST_TIMEOUT = 1.5
RETRY_INTERVAL = 10.0
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK

RunState = Literal["running", "stopped", "starting", "stopping", "failed", "unknown"]
Trigger = Literal["idle", "queued", "submitted"]


@dataclass(frozen=True)
class Observation:
    state: RunState = "unknown"
    has_job: bool = False


class Host(Protocol):
    def observe(self) -> Observation: ...
    def request(self, enabled: bool) -> bool: ...


class SystemdHost:
    @staticmethod
    def _run(*args: str, capture: bool = False) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(
                ("/usr/bin/systemctl", "--user", *args, UNIT),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=HOST_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def observe(self) -> Observation:
        proc = self._run(
            "show", "--all", "--property=LoadState,ActiveState,SubState,Job", capture=True
        )
        if proc is None or proc.returncode or len(proc.stdout) > MAX_BYTES:
            return Observation()
        pairs = [line.partition(b"=") for line in proc.stdout.splitlines()]
        fields = {key: value for key, sep, value in pairs if sep}
        if len(pairs) != 4 or fields.keys() != {b"LoadState", b"ActiveState", b"SubState", b"Job"}:
            return Observation()
        job = fields[b"Job"]  # Empty with --all when there is no job (some versions show 0).
        if fields[b"LoadState"] != b"loaded" or (job and not job.isdigit()):
            return Observation()
        states: dict[bytes, RunState] = {
            b"inactive": "stopped",
            b"activating": "starting",
            b"deactivating": "stopping",
            b"failed": "failed",
        }
        active = fields[b"ActiveState"]
        state = states.get(active, "unknown")
        if active in {b"active", b"reloading", b"refreshing"} and fields[b"SubState"] in {
            b"running",
            b"reload",
            b"reload-signal",
            b"reload-notify",
        }:
            state = "running"
        return Observation(state, bool(job.strip(b"0")))

    def request(self, enabled: bool) -> bool:
        proc = self._run("start" if enabled else "stop", "--no-block")
        return proc is not None and proc.returncode == 0


def _mode(info: os.stat_result) -> int:
    return stat.S_IMODE(info.st_mode)


@contextmanager
def _directory(path: Path, *, create: bool = False) -> Iterator[int]:
    # Walk without following links; keep operations anchored to directory descriptors.
    path = path.absolute()
    if path.anchor != "/" or len(path.parts) < 3 or ".." in path.parts:
        raise ValueError("directory must be inside a private host parent")
    uid = os.geteuid()
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_uid not in {0, uid} or (
                _mode(info) & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX)
            ):
                raise PermissionError("untrusted directory ancestor")
        parent = os.fstat(fd)
        if parent.st_uid != uid or _mode(parent) != 0o700:
            raise PermissionError("directory parent must be host-owned mode 0700")
        created = False
        if create:
            try:
                os.mkdir(path.name, 0o700, dir_fd=fd)
                created = True
            except FileExistsError:
                pass
        child = os.open(path.name, _DIR_FLAGS, dir_fd=fd)
        try:
            if created:
                os.fchmod(child, 0o711)
                os.fsync(fd)
            info = os.fstat(child)
            if info.st_uid != uid or _mode(info) != 0o711:
                raise PermissionError("bind directory must be host-owned mode 0711")
            yield child
        finally:
            os.close(child)
    finally:
        os.close(fd)


def _stat_at(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _check_file(info: os.stat_result, mode: int, *, allow_replaced: bool = False) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or (info.st_nlink != 1 and not (allow_replaced and info.st_nlink == 0))
        or _mode(info) != mode
    ):
        raise PermissionError("unexpected broker file")


def _open_file(fd: int, name: str, flags: int, mode: int) -> int:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    _check_file(info, mode)
    handle = os.open(name, flags | _FILE_FLAGS, dir_fd=fd)
    try:
        current = os.fstat(handle)
        # Atomic state saves can replace a validated inode between stat and open.
        # An already-open old snapshot is safe to read even after its unlink.
        _check_file(current, mode, allow_replaced=name == STATE_NAME)
        if name == LOCK_NAME and not os.path.samestat(info, current):
            raise PermissionError("broker file changed during open")
    except BaseException:
        os.close(handle)
        raise
    return handle


@contextmanager
def _lock(fd: int) -> Iterator[None]:
    # Never unlink the lock inode: later contenders must lock the same inode.
    try:
        handle = os.open(
            LOCK_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600, dir_fd=fd
        )
    except FileExistsError:
        handle = _open_file(fd, LOCK_NAME, os.O_WRONLY, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(handle)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _decode(raw: bytes) -> object:
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)


def _is_revision(value: object) -> bool:
    return type(value) is int and 1 <= value <= MAX_REVISION


@dataclass(frozen=True)
class Config:
    results_enabled: bool = True
    results_revision: int = 1
    enabled: bool = True
    revision: int = 1
    trigger: Trigger = "idle"

    @classmethod
    def load(cls, fd: int) -> Config:
        with os.fdopen(_open_file(fd, STATE_NAME, os.O_RDONLY, 0o644), "rb") as file:
            raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversize broker state")
        data = _decode(raw)
        if (
            not isinstance(data, dict)
            or data.keys() != {"version", "results_enabled", "results_revision", "librechat"}
            or type(data["version"]) is not int
            or data["version"] != 1
        ):
            raise ValueError("invalid broker state")
        lc = data["librechat"]
        if (
            not isinstance(lc, dict)
            or lc.keys() != {"enabled", "revision", "trigger"}
            or type(lc["enabled"]) is not bool
            or not _is_revision(lc["revision"])
            or lc["trigger"] not in ("idle", "queued", "submitted")
            or type(data["results_enabled"]) is not bool
            or not _is_revision(data["results_revision"])
        ):
            raise ValueError("invalid broker state")
        return cls(
            data["results_enabled"],
            data["results_revision"],
            lc["enabled"],
            lc["revision"],
            lc["trigger"],
        )

    def save(self, fd: int) -> None:
        target = _stat_at(fd, STATE_NAME)
        if target is not None:
            _check_file(target, 0o644)
        handle = os.open(
            STAGING_NAME, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600, dir_fd=fd
        )
        try:
            with os.fdopen(handle, "wb") as file:
                file.write(
                    _line(
                        {
                            "version": 1,
                            "results_enabled": self.results_enabled,
                            "results_revision": self.results_revision,
                            "librechat": {
                                "enabled": self.enabled,
                                "revision": self.revision,
                                "trigger": self.trigger,
                            },
                        }
                    )
                )
                file.flush()
                os.fchmod(file.fileno(), 0o644)
                os.fsync(file.fileno())
            os.replace(STAGING_NAME, STATE_NAME, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            if _stat_at(fd, STAGING_NAME) is not None:
                os.unlink(STAGING_NAME, dir_fd=fd)


def _line(data: dict[str, object]) -> bytes:
    return json.dumps(data, separators=(",", ":")).encode("utf-8") + b"\n"


def _error(code: str) -> dict[str, object]:
    return {"ok": False, "code": code}


class Broker:
    """Only the single socket loop can mutate state or dispatch a trigger."""

    def __init__(self, fd: int, host: Host) -> None:
        self.fd, self.host = fd, host
        self.observation = Observation()
        self.retry_at = 0.0
        self.faulted = False
        # A crash before rename can leave only this one staging inode.
        staging = _stat_at(fd, STAGING_NAME)
        if staging is not None:
            _check_file(staging, 0o644 if _mode(staging) == 0o644 else 0o600)
            _unlink_same(fd, STAGING_NAME, staging)
        if _stat_at(fd, STATE_NAME) is None:
            Config().save(fd)  # Defaults are policy, not an instruction to start/restart.
        self.config = Config.load(fd)

    def _commit(self, config: Config) -> None:
        try:
            config.save(self.fd)
        except OSError:
            # A rename may have happened before an fsync error. Stop rather than
            # processing any more requests against potentially stale memory.
            self.faulted = True
            raise
        self.config = config

    def poll(self) -> None:
        self.observation = self.host.observe()
        state, cfg = self.observation.state, self.config
        if cfg.trigger == "idle" or self.observation.has_job or state in {"unknown", "stopping"}:
            return
        if state == "starting" and (cfg.enabled or cfg.trigger == "submitted"):
            return
        goal = "running" if cfg.enabled else "stopped"
        if state == goal or (state == "failed" and not cfg.enabled) or cfg.trigger == "submitted":
            # The submitted job settled. Keep desired and actual distinct rather
            # than silently restarting on a failed or skipped start.
            self._commit(replace(cfg, trigger="idle"))
        elif time.monotonic() >= self.retry_at:
            # Check the manager first, including its queued job: this avoids
            # sending duplicate stops during a long drain or on crash recovery.
            if self.host.request(cfg.enabled):
                self._commit(replace(cfg, trigger="submitted"))
            self.retry_at = time.monotonic() + RETRY_INTERVAL

    def _module(
        self, module: Literal["librechat", "results"], *, just_queued: bool = False
    ) -> dict[str, object]:
        cfg = self.config
        if module == "results":
            return {
                "id": module,
                "category": "application",
                "enabled": cfg.results_enabled,
                "revision": cfg.results_revision,
                "pending": False,
                "state": "running" if cfg.results_enabled else "stopped",
            }
        pending = cfg.trigger != "idle"
        state = self.observation.state
        if just_queued or (pending and state in {"running", "stopped"}):
            state = "starting" if cfg.enabled else "stopping"
        return {
            "id": module,
            "category": "preprocessing",
            "enabled": cfg.enabled,
            "revision": cfg.revision,
            "state": state,
            "pending": pending,
        }

    def handle(self, request: object) -> dict[str, object]:
        if self.faulted:
            return _error("unavailable")
        if not isinstance(request, dict):
            return _error("invalid_request")
        if request == {"op": "list"}:
            return {
                "ok": True,
                "data": {"modules": [self._module("librechat"), self._module("results")]},
            }
        if request.keys() != {"op", "id", "enabled", "expected_revision"} or request["op"] != "set":
            return _error("invalid_request")
        module, enabled, expected = request["id"], request["enabled"], request["expected_revision"]
        if (
            module not in ("librechat", "results")
            or type(enabled) is not bool
            or type(expected) is not int
        ):
            return _error("invalid_request")
        cfg = self.config
        results = module == "results"
        revision = cfg.results_revision if results else cfg.revision
        if expected != revision:
            return _error("conflict")
        changed = enabled != (cfg.results_enabled if results else cfg.enabled)
        if changed:
            if revision == MAX_REVISION:
                return _error("unavailable")
            try:
                if results:
                    self._commit(
                        replace(cfg, results_enabled=enabled, results_revision=revision + 1)
                    )
                else:
                    self._commit(
                        replace(cfg, enabled=enabled, revision=revision + 1, trigger="queued")
                    )
                    self.retry_at = 0.0
            except OSError:
                return _error("unavailable")
        return {
            "ok": True,
            "data": self._module(
                "results" if results else "librechat", just_queued=changed and not results
            ),
        }


def _read_request(conn: socket.socket) -> object:
    deadline = time.monotonic() + FRAME_TIMEOUT
    raw = bytearray()
    while len(raw) < MAX_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        conn.settimeout(remaining)
        chunk = conn.recv(MAX_BYTES - len(raw))
        if not chunk:
            break
        raw.extend(chunk)
        if b"\n" in chunk:
            frame, _, trailing = raw.partition(b"\n")
            if not trailing:
                return _decode(bytes(frame))
            break
    raise ValueError("invalid request framing")


def _serve_one(conn: socket.socket, broker: Broker) -> None:
    try:
        try:
            request = _read_request(conn)
        except (ValueError, RecursionError, TimeoutError):
            response = _error("invalid_request")
        else:
            response = broker.handle(request)
        conn.settimeout(FRAME_TIMEOUT)
        conn.sendall(_line(response))
    except OSError:
        pass  # A disconnect never rolls back a persisted desired change.


def _unlink_same(fd: int, name: str, original: os.stat_result) -> None:
    current = _stat_at(fd, name)
    if current is not None and os.path.samestat(original, current):
        os.unlink(name, dir_fd=fd)


def _remove_stale_socket(fd: int, address: str) -> None:
    info = _stat_at(fd, SOCKET_NAME)
    if info is None:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise PermissionError("unexpected socket path")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(address)
        except OSError as exc:
            if exc.errno != errno.ECONNREFUSED:
                raise
        else:
            raise OSError("module broker socket already listening")
    _unlink_same(fd, SOCKET_NAME, info)


def serve(directory: Path, host: Host, stop: Callable[[], bool]) -> None:
    with _directory(directory, create=True) as fd, _lock(fd):
        # Bind through the opened directory, not a path that could follow links.
        address = f"/proc/self/fd/{fd}/{SOCKET_NAME}"
        _remove_stale_socket(fd, address)
        broker = Broker(fd, host)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(address)
            owned = os.stat(SOCKET_NAME, dir_fd=fd, follow_symlinks=False)
            try:
                # O_PATH pins the inode without connecting; chmod via procfs
                # also works on older Linux without fchmodat2.
                socket_fd = os.open(SOCKET_NAME, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    current = os.fstat(socket_fd)
                    if not stat.S_ISSOCK(current.st_mode) or not os.path.samestat(owned, current):
                        raise PermissionError("broker socket changed during bind")
                    os.chmod(f"/proc/self/fd/{socket_fd}", 0o666)
                finally:
                    os.close(socket_fd)
                listener.listen(16)
                listener.settimeout(0.25)
                next_poll = 0.0
                while not stop():
                    if time.monotonic() >= next_poll:
                        broker.poll()
                        next_poll = time.monotonic() + POLL_INTERVAL
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        _serve_one(conn, broker)
                    if broker.faulted:
                        raise OSError("broker state persistence failed")
            finally:
                _unlink_same(fd, SOCKET_NAME, owned)


def check_enabled(directory: Path) -> bool:
    try:
        with _directory(directory) as fd:
            return Config.load(fd).enabled
    except (OSError, ValueError, RecursionError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("command", nargs="?", choices=("serve", "check-enabled"), default="serve")
    args = parser.parse_args(argv)
    if args.command == "check-enabled":
        return 0 if check_enabled(args.directory) else 1

    stopping = False

    def terminate(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, terminate)
    try:
        serve(args.directory, SystemdHost(), lambda: stopping)
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RecursionError) as exc:
        print(f"module broker could not continue: {exc.__class__.__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
