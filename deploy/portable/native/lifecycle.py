"""Local Linux process control. A detached start is acknowledged only by its own child."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import signal
import socket
import ssl
import struct
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .site_config import Settings


class LifecycleError(RuntimeError):
    """Only fixed, user-safe diagnostics belong here."""


def control_address(data):
    # Linux abstract UDS: no stale PID/socket files, length independent of XDG paths.
    st = data.stat()
    identity = f"{os.getuid()}:{st.st_dev}:{st.st_ino}".encode("ascii")
    return "\0ear-portable-v1-" + hashlib.sha256(identity).hexdigest()


def channel():
    return socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)


def peer_is_user(conn):
    size = struct.calcsize("3i")
    _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))
    return uid == os.getuid()


def request(address, action):
    with channel() as conn:
        conn.settimeout(90 if action == b"stop" else 10)
        try:
            conn.connect(address)
        except ConnectionRefusedError:
            return None
        if not peer_is_user(conn):
            raise LifecycleError("not this user's service")
        conn.sendall(action)
        return conn.recv(4096)


def status(address):
    reply = request(address, b"inspect")
    if reply == b"":  # Older supervisors implement only the short 'status' reply.
        reply = request(address, b"status")
        if reply in (b"starting", b"listening"):
            return {"status": reply.decode("ascii")}
    if reply is None:
        return {"status": "stopped"}
    return json.loads(reply)


def stop(address):
    reply = request(address, b"stop")
    if reply is None:
        return False
    if reply != b"stopped":
        raise LifecycleError("shutdown not confirmed; check status and logs before retrying")
    return True


def web_live(port, bind="127.0.0.1", url=None, tls=None):
    address = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    conn = http.client.HTTPConnection(address, port, timeout=2)
    try:
        headers = {}
        if url:
            target = urlsplit(url)
            headers["Host"] = target.netloc
            if tls:
                conn.connect()
                conn.sock = tls.wrap_socket(conn.sock, server_hostname=target.hostname)
        conn.request("GET", "/health/live", headers=headers)
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


class _StartupCancelled(Exception):
    """Raised only at explicit activation boundaries, never by a signal handler."""


class Control:
    def __init__(self, port, log, notify):
        self.port = port
        self.endpoint: tuple[Settings, ssl.SSLContext | None] | None = None
        self.log = log
        self.notify = notify
        self.since = time.monotonic()
        self.done = threading.Event()
        self.stop_reply: socket.socket | None = None
        self.ready = False
        self.runtime: tuple[Any, Callable] | None = None
        self.failed = False
        self.stopping = False

    def request_stop(self, *_):
        self.stopping = True
        if self.runtime:
            self.runtime[0].should_exit = True

    def check_starting(self):
        if self.failed:
            raise LifecycleError("service checks failed; check logs")
        if self.stopping:
            raise _StartupCancelled

    @contextlib.contextmanager
    def signals(self):
        # Cover acquisition and teardown as well as every Web generation. Signals
        # only set flags: never unwind a database write or a partially acquired lane.
        def reload_web(*_):
            if self.runtime and not self.stopping:
                self.runtime[0].reload_requested = True

        with contextlib.ExitStack() as stack:
            for sig, handler in (
                (signal.SIGTERM, self.request_stop),
                (signal.SIGINT, self.request_stop),
                (signal.SIGHUP, reload_web),
            ):
                previous = signal.signal(sig, handler)
                stack.callback(signal.signal, sig, previous)
            with contextlib.suppress(_StartupCancelled):
                yield

    def snapshot(self):
        site, probe = self.endpoint or (None, None)
        result = {"port": self.port, "uptime_seconds": int(time.monotonic() - self.since)}
        if site is not None:
            result.update(port=site.port, bind=site.bind, url=site.url)
        if self.stopping:
            return dict(result, status="stopping")
        if not self.runtime or not self.runtime[0].started:
            return dict(result, status="starting")
        server, inspect_runtime = self.runtime
        if server.should_exit:
            return dict(result, status="stopping")
        try:
            accounts, database, provisioner = inspect_runtime()
            web = (
                web_live(site.port, site.bind, site.url, probe)
                if site is not None
                else web_live(self.port)
            )
        except Exception:
            return dict(result, status="degraded")
        if self.stopping:
            return dict(result, status="stopping")
        return dict(
            result,
            status="running" if web and database and provisioner else "degraded",
            web=web,
            postgresql=database,
            provisioner=provisioner,
            accounts=accounts,
        )

    def serve(self, listener):
        try:
            while not self.done.is_set():
                if not self.ready and self.runtime and self.runtime[0].started:
                    if self.snapshot()["status"] != "running" or self.runtime[0].should_exit:
                        raise LifecycleError("startup probe failed")
                    self.log.write("Web, PostgreSQL and provisioner ready")
                    if self.stopping:
                        return  # Never acknowledge a start cancelled during the readiness check.
                    if self.notify is not None:
                        self.notify.sendall(b"ready")
                        self.notify.close()
                    self.ready = True
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                with conn, contextlib.suppress(OSError):
                    conn.settimeout(1)
                    if not peer_is_user(conn):
                        continue
                    action = conn.recv(32)
                    if action == b"inspect":
                        conn.sendall(json.dumps(self.snapshot()).encode())
                    elif action == b"status":
                        conn.sendall(b"listening" if self.ready else b"starting")
                    elif action == b"reload" and self.ready and self.runtime and not self.stopping:
                        self.runtime[0].reload_requested = True
                        conn.sendall(b"requested")
                    elif action == b"stop" and self.ready and self.runtime and not self.stopping:
                        self.stop_reply = conn.dup()
                        self.request_stop()
        except Exception:
            if not self.done.is_set():
                self.failed = True
                self.request_stop()

    @contextlib.contextmanager
    def listen(self, address, operation):
        with channel() as listener:
            try:
                listener.bind(address)
            except OSError as exc:
                raise LifecycleError("instance already bound; check status") from exc
            listener.listen(8)
            listener.settimeout(0.1)
            operation.close()  # The detached parent holds its own copy until acknowledgement.
            thread = threading.Thread(target=self.serve, args=(listener,), daemon=True)
            thread.start()
            clean = False
            try:
                yield
                if not self.ready or self.failed:
                    raise LifecycleError("service checks failed; check logs")
                self.log.write("shutdown complete")
                clean = True
            finally:
                # Do not acknowledge stop before the database, workers, web and singleton close.
                self.done.set()
                listener.close()
                thread.join(10)
                if self.stop_reply is not None:
                    with self.stop_reply, contextlib.suppress(OSError):
                        if clean and not thread.is_alive():
                            self.stop_reply.sendall(b"stopped")


def detach(operation, launch):
    # Single-threaded CLI, before loading the application or starting any workers.
    # No inherited terminal, pipes, service-manager descriptors or working directory.
    parent, child = socket.socketpair(type=socket.SOCK_SEQPACKET)
    with parent, child:
        if os.fork() == 0:
            code = 1
            try:
                parent.close()
                os.setsid()
                os.chdir("/")
                with open(os.devnull, "r+b", buffering=0) as null:
                    for fd in range(3):
                        os.dup2(null.fileno(), fd)
                for fd in map(int, os.listdir("/proc/self/fd")):
                    if fd > 2 and fd not in (child.fileno(), operation.fileno()):
                        with contextlib.suppress(OSError):
                            os.close(fd)
                launch(child)
                code = 0
            except (Exception, SystemExit):
                with contextlib.suppress(OSError):
                    child.sendall(b"failed")
            finally:
                os._exit(code)
        child.close()
        parent.settimeout(240)
        try:
            if parent.recv(32) != b"ready":
                raise LifecycleError("start failed; check ear logs")
        except TimeoutError as exc:
            raise LifecycleError("startup timed out; check status and logs") from exc
