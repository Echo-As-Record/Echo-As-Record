"""Private Compose jail sidecar. Only the installed supervisor UID may open a lease."""

from __future__ import annotations

import array
import asyncio
import ctypes
import fcntl
import json
import os
import signal
import socket
import stat
import struct
import sys
import time
from contextlib import ExitStack, suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backend
import ledger

LINK = Path("/link")
CONTROL = LINK / "control.sock"
SUPERVISOR = 10001


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


async def _read(conn: socket.socket) -> dict:
    # Different PID namespaces: the numeric PID may be zero, both mapped IDs must match.
    peer = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    if struct.unpack("=iII", peer)[1:] != (SUPERVISOR, SUPERVISOR):
        raise PermissionError("unexpected supervisor credentials")
    raw = bytearray()
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(4):
        while b"\n" not in raw and len(raw) < 4096:
            data = await loop.sock_recv(conn, 4096 - len(raw))
            if not data:
                raise ValueError("incomplete command")
            raw.extend(data)
    if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise ValueError("expected a single bounded command")
    parsed = json.loads(raw.decode("ascii"), object_pairs_hook=_unique)
    if not isinstance(parsed, dict):
        raise ValueError("expected an object")
    return parsed


def _send_fd(conn: socket.socket, kind: bytes, endpoint: socket.socket) -> None:
    # One byte always carries exactly one descriptor. Never buffer a partial send
    # or leave open descriptors queued in the daemon if the supervisor is stalled.
    rights = array.array("i", [endpoint.fileno()])
    if conn.sendmsg([kind], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)]) != 1:
        raise ConnectionError("service descriptor undelivered")


# Only fixed categories cross the jail boundary (see portable/service.py). Treat
# the status as an untrusted diagnostic, never as a reason to relax supervision.
_WORKER_FAILURE = {
    70: "database-connect-timeout",
    71: "relay-stopped",
    72: "storage-stopped",
    73: "gateway-stopped",
    74: "storage-start-failed",
    75: "gateway-start-failed",
    76: "service-failed",
}


def _report(event: str, since: float) -> None:
    # No identifiers, exception text or grant data. A broken log sink must not
    # change the result of a bind or prevent reaping a child.
    with suppress(OSError):
        print(
            f"account {event} elapsed_ms={int((time.monotonic() - since) * 1000)}", file=sys.stderr
        )


def _bind_child(parent, locks, output, claim, grant, resume, image):
    """One trusted writer, not a service. Never return to the inherited event loop."""
    try:
        signal.set_wakeup_fd(-1)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_DFL)
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
            os._exit(121)
        # Keep both flock descriptions until exit, even if the daemon dies.
        # No listener, lease, selector or worker channel may survive in the helper.
        first = 3
        for fd in sorted((*locks, output)):
            if first < fd and libc.close_range(first, fd - 1, 0):
                os._exit(121)
            first = fd + 1
        if libc.close_range(first, ctypes.c_uint(-1), 0):
            os._exit(121)
        uid = ledger.bind(claim, grant, resume, image)
        if os.write(output, struct.pack("=I", uid)) != 4:
            os._exit(121)
        os._exit(0)
    except ledger.ImageError:
        os._exit(122)
    except (PermissionError, ValueError):
        os._exit(123)
    except BaseException:
        os._exit(124)


async def _reap_writer(pid: int) -> int:
    loop = asyncio.get_running_loop()
    exited = asyncio.Event()
    try:
        with ExitStack() as stack:
            fd = os.pidfd_open(pid)
            stack.callback(os.close, fd)
            loop.add_reader(fd, exited.set)
            stack.callback(loop.remove_reader, fd)
            await exited.wait()
    except BaseException:
        # Shutdown normally drains the writer. On cancellation or pidfd setup
        # failure the unreaped, same-UID child still pins its PID. Never unlock
        # a second bind until this one is dead.
        try:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        finally:
            os.waitpid(pid, 0)
        raise
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


class Lease:
    def __init__(self, uid: int, conn: socket.socket):
        self.uid = uid
        self.conn = conn
        self.pid = -1
        self.alive = False
        self.exited = asyncio.Event()

    async def _forward(self, listener, kind):
        loop = asyncio.get_running_loop()
        while True:
            accepted, _ = await loop.sock_accept(listener)
            with accepted:
                backend.require_peer(accepted, self.pid, self.uid)
                accepted.setblocking(True)
                _send_fd(self.conn, kind, accepted)

    async def _restricted(self, channel: socket.socket, model_port: bool):
        """Translate one authenticated tag into a private stream; never accept a path."""
        channel.setblocking(False)
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        loop.add_reader(channel.fileno(), ready.set)
        try:
            while True:
                await ready.wait()
                ready.clear()
                try:
                    tag = backend.authenticated_read(channel, self.pid, self.uid)
                except BlockingIOError:
                    continue  # A queued readiness notification may already be consumed.
                if tag == b"s":
                    with backend.connect_service(
                        self.uid, self.pid, "storage.sock", timeout=0.3
                    ) as client:
                        client.setblocking(True)
                        _send_fd(channel, tag, client)
                elif tag in (b"p", b"b") or (model_port and tag == b"m"):
                    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
                    with left, right:
                        _send_fd(self.conn, tag, left)
                        _send_fd(channel, tag, right)
                else:
                    raise PermissionError("invalid service port")
        finally:
            loop.remove_reader(channel.fileno())

    async def _stop(self, pidfd: int):
        self.alive = False
        if not self.exited.is_set():
            with (
                suppress(OSError),
                backend.connect_service(self.uid, self.pid, "control.sock", timeout=0.25) as stop,
            ):
                stop.sendall(b"stop\n")
                stop.recv(32)
            try:
                await asyncio.wait_for(self.exited.wait(), timeout=4)
            except TimeoutError:
                # No KILL capability. A trusted same-UID helper can target ONLY this pidfd.
                ledger.terminate_owned(self.uid, pidfd)
                await asyncio.wait_for(self.exited.wait(), timeout=2)
        pid, status = os.waitpid(self.pid, os.WNOHANG)
        if pid != self.pid:
            raise RuntimeError("service did not exit")
        return os.waitstatus_to_exitcode(status)

    async def run(self, *, publication: tuple[str, str] | None = None, model_port: bool = False):
        loop = asyncio.get_running_loop()
        since = time.monotonic()
        with ExitStack() as stack:
            grants = {}
            endpoints = [(".s.PGSQL.5432", b"p"), ("broker.sock", b"b")]
            if model_port:
                endpoints.append(("model.sock", b"m"))
            for name, kind in [] if backend.RESTRICTED else endpoints:
                sock = stack.enter_context(backend.grant_listener(self.uid, name))
                sock.setblocking(False)
                grants[sock] = kind
            self.pid, channel = backend.spawn_service(
                self.uid, publication=publication, model_port=model_port
            )
            stack.enter_context(channel)
            try:
                pidfd = os.pidfd_open(self.pid)
                stack.callback(os.close, pidfd)
                loop.add_reader(pidfd, self.exited.set)
                stack.callback(loop.remove_reader, pidfd)
            except BaseException:
                # Cannot safely track lifetime. Do not orphan children or keep serving.
                os._exit(125)
            jobs: list[asyncio.Task[object]] = []
            reason = "lease-ack-failed"
            try:
                # Ack means the lease is accepted, NOT that Storage is ready. Forward no
                # PG or broker streams until the entire ack has entered the socket.
                async with asyncio.timeout(3):
                    await loop.sock_sendall(self.conn, b"ok\n")
                self.alive = True
                jobs = [
                    asyncio.create_task(self._forward(sock, kind)) for sock, kind in grants.items()
                ]
                if backend.RESTRICTED:
                    jobs.append(asyncio.create_task(self._restricted(channel, model_port)))
                peer = asyncio.create_task(loop.sock_recv(self.conn, 1))
                worker = asyncio.create_task(self.exited.wait())
                jobs.extend([peer, worker])
                done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
                if worker in done:
                    reason = "worker-exited"
                elif peer in done:
                    reason = "lease-closed"
                else:
                    reason = "forwarding-stopped"
            finally:
                self.alive = False
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                try:
                    code = await self._stop(pidfd)
                except BaseException:
                    # Unexpected lifecycle uncertainty: terminate this container rather
                    # than run a replacement alongside a potentially live instance.
                    os._exit(126)
                if code:
                    reason = _WORKER_FAILURE.get(code, "worker-failed")
                _report(reason, since)

    def send_service(self, conn: socket.socket, name: str):
        if not self.alive or self.exited.is_set():
            raise PermissionError("inactive worker")
        with backend.connect_service(self.uid, self.pid, name, timeout=0.3) as client:
            client.setblocking(True)
            _send_fd(conn, b"s", client)


class Server:
    def __init__(self, locks: tuple[int, ...]):
        self.locks = locks
        self.writer = asyncio.Lock()
        self.pending: set[str] = set()
        self.leases: dict[str, Lease] = {}
        self.image = ledger.runtime_digest(backend.TEMPLATE)
        self.closing = False

    async def _bind(self, claim, grant, resume, image) -> int:
        # The supervisor must remain single-threaded (fork/chroot). The whole
        # operation, including copytree and fsync, runs outside the forwarding loop.
        since = time.monotonic()
        result = "bind-failed"
        try:
            read, write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            with os.fdopen(read, "rb", buffering=0) as stream:
                parent = os.getpid()
                try:
                    pid = os.fork()
                    if not pid:
                        _bind_child(parent, self.locks, write, claim, grant, resume, image)
                        os._exit(125)
                finally:
                    os.close(write)
                code = await _reap_writer(pid)
                if code == 122:
                    result = "image-verification-failed"
                elif code == 123:
                    result = "bind-rejected"
                reply = stream.read(5)
                if code or not reply or len(reply) != 4:
                    raise RuntimeError("account binding failed")
                (uid,) = struct.unpack("=I", reply)
                result = "bound"
                return uid
        finally:
            _report(result, since)

    def _check_start(self, conn):
        if self.closing:
            raise ConnectionAbortedError("supervisor stopping")
        try:
            conn.recv(1, socket.MSG_DONTWAIT)
        except BlockingIOError:
            return  # A live start connection must remain silent until the ack.
        raise ConnectionAbortedError("abandoned or invalid lease")

    async def handle(self, conn: socket.socket):
        started = False
        with conn:
            try:
                data = await _read(conn)
                if self.closing:
                    return
                if data == {"op": "ping"}:
                    await asyncio.get_running_loop().sock_sendall(conn, b"ok\n")
                    return
                claim = ledger.check_claim(data["claim"])
                op = data["op"]
                if op == "start":
                    if claim in self.leases or claim in self.pending:
                        raise PermissionError("active claim")
                    publication = None
                    model_port = "model_port" in data
                    if model_port and data.pop("model_port") is not True:
                        raise ValueError("invalid account model port")
                    fields = {"op", "claim", "grant", "resume"}
                    if set(data) == fields | {"publication"}:
                        policy = data["publication"]
                        if type(policy) is not dict or set(policy) != {"principal", "profile"}:
                            raise ValueError("invalid publication fields")
                        publication = backend.check_publication(
                            policy["principal"], policy["profile"]
                        )
                        if any(
                            publication[1] == data["grant"][k]
                            for k in ("password", "broker", "writer")
                        ):
                            raise ValueError("private publication value")
                    elif set(data) != fields:
                        raise ValueError("invalid start fields")
                    # Only the original grant enters the persistent ownership ledger.
                    self.pending.add(claim)
                    try:
                        async with self.writer:
                            self._check_start(conn)
                            uid = await self._bind(claim, data["grant"], data["resume"], self.image)
                            self._check_start(conn)
                            lease = self.leases[claim] = Lease(uid, conn)
                    finally:
                        self.pending.remove(claim)
                    started = True
                    try:
                        await lease.run(publication=publication, model_port=model_port)
                    finally:
                        del self.leases[claim]
                elif op in ("storage", "gateway") and set(data) == {"op", "claim"}:
                    self.leases[claim].send_service(conn, op + ".sock")
                else:
                    raise ValueError("invalid request")
            except Exception:
                # Never print a grant, a user-supplied path or an exception body. After
                # acceptance, failure is EOF only; text would corrupt the rights stream.
                if not started:
                    with suppress(OSError):
                        conn.send(b"no\n")

    async def serve(self, listener):
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        shutdown = asyncio.create_task(stop.wait())
        requests = set()
        try:
            while not stop.is_set():
                accept = asyncio.create_task(loop.sock_accept(listener))
                await asyncio.wait((accept, shutdown), return_when=asyncio.FIRST_COMPLETED)
                if not accept.done():
                    accept.cancel()
                    await asyncio.gather(accept, return_exceptions=True)
                    break
                conn, _ = accept.result()
                if stop.is_set():
                    conn.close()
                    break
                task = asyncio.create_task(self.handle(conn))
                requests.add(task)
                task.add_done_callback(requests.discard)
        finally:
            self.closing = True
            shutdown.cancel()
            # Interrupt reads; never cancel a lease in the middle of reaping a worker.
            for lease in self.leases.values():
                with suppress(OSError):
                    lease.conn.shutdown(socket.SHUT_RDWR)
            await asyncio.gather(shutdown, *requests, return_exceptions=True)


def main():
    global LINK, CONTROL, SUPERVISOR
    os.umask(0o077)
    if len(sys.argv) != 1:
        if len(sys.argv) != 4 or sys.argv[1] != "--restricted":
            raise ValueError("invalid supervisor arguments")
        base = Path(sys.argv[2])
        from ear_instance import installed

        profile = installed()
        if base != profile.base:
            raise ValueError("wrong instance state")
        SUPERVISOR = profile.user
        backend.configure_restricted(base, Path(sys.argv[3]), accounts=profile.accounts)
        LINK = base / "link"
        CONTROL = LINK / "control.sock"
        ledger.CLAIMS = backend.POOL / ".claims"
    backend.check_service_profile()
    # Lock both volume roots, not the socket inode. An interrupted release must not
    # coexist with a second writer even if its caller provides a different link volume.
    with ExitStack() as stack:
        locks = []
        for path in (LINK, ledger.CLAIMS):
            if path == ledger.CLAIMS:
                path.mkdir(mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locks.append(fd)
            if path == LINK:
                info = os.fstat(fd)
                if (
                    not os.listdir(fd)
                    and info.st_uid == info.st_gid == 0
                    and stat.S_IMODE(info.st_mode)
                    in ((0o700,) if backend.RESTRICTED else (0o700, 0o755))
                ):
                    os.fchown(fd, 0, SUPERVISOR)
                    os.fchmod(fd, 0o710)
                    os.fsync(fd)
                backend._check(LINK, 0, SUPERVISOR, stat.S_IFDIR | 0o710)
                if set(os.listdir(fd)) - {CONTROL.name}:
                    raise PermissionError("unexpected control volume contents")
            else:
                backend._check(ledger.CLAIMS, 0, 0, stat.S_IFDIR | 0o700)
        server = Server(tuple(locks))
        if os.path.lexists(CONTROL):
            backend._check(CONTROL, 0, SUPERVISOR, stat.S_IFSOCK | 0o620)
            ledger.remove_stale(CONTROL)
        listener = stack.enter_context(socket.socket(socket.AF_UNIX))
        listener.bind(str(CONTROL))
        os.chown(CONTROL, 0, SUPERVISOR)
        CONTROL.chmod(0o620)
        listener.listen(64)
        listener.setblocking(False)
        asyncio.run(server.serve(listener))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("private service supervisor unavailable") from None
