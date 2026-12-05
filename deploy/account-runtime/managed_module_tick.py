"""Bounded AF_UNIX wakeup for a separately deployed, subject/module-specific worker.

Frames carry a short-lived claim ticket, never a command, business payload,
reusable credential or file descriptor.
The host must call tick only under its existing mapped scheduler owner lock. A
worker owns no scheduler: each successfully admitted frame invokes at most one
package operation; its authoritative claim/complete API has the final say.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import importlib
import json
import os
import re
import secrets
import signal
import socket
import stat
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from ear_api.account_module_controls import STOCK_MODULES
from ear_api.private_settings import PrivateSettingsFile
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

_ID = r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"
_SUBJECT = r"^[a-z0-9][a-z0-9_-]{0,31}$"
_OPERATION = re.compile(r"[a-f0-9]{32}\Z")
_LIMIT = 1024
_DONE = ("idle", "done", "not_admitted")


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(pattern=_SUBJECT, max_length=32)
    module_id: str = Field(pattern=_ID, max_length=55)
    socket_path: Path
    worker_uid: int = Field(gt=0, lt=2**32 - 1, strict=True)
    permit_token: SecretStr = Field(repr=False)

    @field_validator("socket_path", mode="before")
    @classmethod
    def canonical(cls, value):
        s = str(value)
        if (
            not s.startswith("/")
            or s.startswith("//")
            or str(Path(s)) != s
            or ".." in Path(s).parts
            or len(os.fsencode(s)) > 107
        ):
            raise ValueError("canonical absolute socket path required")
        return value

    @field_validator("permit_token")
    @classmethod
    def credential(cls, value: SecretStr) -> SecretStr:
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", value.get_secret_value()):
            raise ValueError("invalid permit credential")
        return value


class Extensions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    bindings: tuple[Binding, ...] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def isolated(self) -> Self:
        if any(b.module_id in STOCK_MODULES for b in self.bindings):
            raise ValueError("external bindings cannot replace built-in work")
        for values in (
            [(b.subject, b.module_id) for b in self.bindings],
            [b.socket_path for b in self.bindings],
            [b.worker_uid for b in self.bindings],
            [b.permit_token.get_secret_value() for b in self.bindings],
        ):
            if len(values) != len(set(values)):
                raise ValueError("duplicate module execution authority")
        return self


def _object(body: bytes) -> dict:
    def unique(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("ambiguous frame")
        return values

    value = json.loads(body, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("object required")
    return value


def permitted(origin: str, token: SecretStr, subject: str, module_id: str) -> bool:
    """Read only the local formal API; never follow redirects, proxies or supplied paths."""
    if not re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{0,4}", origin):
        raise ValueError("canonical formal loopback origin required")
    port = urlsplit(origin).port
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(
            "GET",
            "/v1/module-worker/permit",
            headers={"Authorization": "Bearer " + token.get_secret_value()},
        )
        r = conn.getresponse()
        if r.status != 200:
            return False
        raw = r.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            return False
        value = _object(raw)
        return (
            set(value) == {"subject", "module_id", "enabled"}
            and value["subject"] == subject
            and value["module_id"] == module_id
            and value["enabled"] is True
        )
    finally:
        conn.close()


def _peer(stream: socket.socket) -> int:
    size = struct.calcsize("3i")
    pid, uid, _ = struct.unpack(
        "3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size)
    )
    if pid <= 0:
        raise ValueError("unverified peer")
    return uid


def _recv(stream: socket.socket, timeout: float) -> dict:
    chunks = bytearray()
    deadline = time.monotonic() + timeout
    while len(chunks) <= _LIMIT:
        stream.settimeout(max(0, deadline - time.monotonic()))
        chunk = stream.recv(_LIMIT + 1 - len(chunks))
        if not chunk:
            return _object(bytes(chunks))
        chunks.extend(chunk)
    raise ValueError("oversized frame")


def _send(stream: socket.socket, value: dict) -> None:
    stream.sendall(json.dumps(value, separators=(",", ":")).encode())
    stream.shutdown(socket.SHUT_WR)


def serve_once(
    listener: socket.socket,
    *,
    subject: str,
    module_id: str,
    scheduler_uid: int,
    permit: Callable[[], bool],
    tick: Callable[[dict], Literal["idle", "done"]],
) -> None:
    """A package-owned foreground worker calls this in its serial accept loop.

    Caller configures the listener and its ACL under the package's dedicated
    non-root UID, and supplies a real permit check for this identity. `tick`
    claims at most once, completes durably before 'done', and raises on ambiguity.
    Exceptions close the socket without a terminal ACK; never retry here.
    """
    if (
        listener.family != socket.AF_UNIX
        or os.geteuid() in (0, scheduler_uid)
        or not re.fullmatch(_SUBJECT, subject)
        or not re.fullmatch(_ID, module_id)
    ):
        raise ValueError("invalid worker deployment")
    stream, _ = listener.accept()
    with stream:
        if _peer(stream) != scheduler_uid:
            return
        req = _recv(stream, 3)
        ticket = req.get("ticket")
        if type(ticket) is not dict or set(ticket) != {"operation", "expires", "proof"}:
            return
        op = ticket["operation"]
        identity = {"v": "1", "subject": subject, "module_id": module_id}
        if (
            not isinstance(op, str)
            or not _OPERATION.fullmatch(op)
            or type(ticket["expires"]) is not int
            or not isinstance(ticket["proof"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", ticket["proof"])
            or req != {**identity, "ticket": ticket}
        ):
            return
        status = tick(ticket) if permit() is True else "not_admitted"
        if status not in _DONE:
            raise ValueError("uncertain package outcome")
        _send(stream, {**identity, "operation": op, "status": status})


_LEDGER = "managed-module-pending.json"


def _store(owner: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(
        owner / _LEDGER, 16384, "module_ledger_unavailable", trusted_parents=True
    )


def init_ledger(owner: Path) -> None:
    """Offline operator initialization for a NEW ledger only; never reset an existing one."""
    f = _store(owner)
    with f.locked(write=True) as fd:
        if f.read(fd) is not None:
            raise ValueError("module ledger already exists")
        f.write(fd, b'{"version":1,"pending":{}}')


def _ledger(raw: bytes | None) -> dict[str, str]:
    if raw is None:
        raise ValueError("initialize module ledger offline")
    obj = _object(raw)
    if (
        set(obj) != {"version", "pending"}
        or type(obj["version"]) is not int
        or obj["version"] != 1
        or not isinstance(obj["pending"], dict)
    ):
        raise ValueError("invalid module ledger")
    pending = obj["pending"]
    for k, v in pending.items():
        subject, sep, module = k.partition(":")
        if (
            not sep
            or not re.fullmatch(_SUBJECT, subject)
            or not re.fullmatch(_ID, module)
            or len(module) > 55
            or not isinstance(v, str)
            or not _OPERATION.fullmatch(v)
        ):
            raise ValueError("invalid module fence")
    return pending


def _reserve(owner: Path, key: str, operation: str, *, release: bool = False) -> bool:
    f = _store(owner)
    with f.locked(write=True) as fd:
        pending = _ledger(f.read(fd))
        if release:
            if pending.get(key) != operation:
                raise ValueError("uncertain module fence")
            del pending[key]
        elif key in pending:
            return False
        else:
            pending[key] = operation
        f.write(fd, json.dumps({"version": 1, "pending": pending}).encode())
        return True


def dispatch(
    owner: Path, b: Binding, origin: str, eligible: Callable[[], bool], *, timeout: float = 30
) -> str:
    """One attempt under the caller's owner lock. No automatic release on a lost reply."""
    key = b.subject + ":" + b.module_id
    reserved = False
    try:
        f = _store(owner)
        with f.locked(write=False) as fd:
            if key in _ledger(f.read(fd)):
                return "unknown"
        if b.worker_uid == os.geteuid() or not eligible():
            return "not_admitted"
        parent = b.socket_path.parent.lstat()
        st = b.socket_path.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != b.worker_uid
            or stat.S_IMODE(parent.st_mode) not in {0o700, 0o710, 0o750}
            or not stat.S_ISSOCK(st.st_mode)
            or st.st_uid != b.worker_uid
            or stat.S_IMODE(st.st_mode) not in {0o600, 0o660}
            or b.socket_path.resolve(strict=True) != b.socket_path
        ):
            return "unavailable"
        # A real lifecycle/view proof can take several seconds. Complete it and
        # perform the authoritative scoped check BEFORE waking the worker. The
        # worker rechecks at handoff, and claim rechecks on the data plane.
        if not permitted(origin, b.permit_token, b.subject, b.module_id):
            return "not_admitted"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(3)
            stream.connect(str(b.socket_path))
            if _peer(stream) != b.worker_uid:
                return "not_admitted"
            operation = secrets.token_hex(16)
            ident = {"v": "1", "subject": b.subject, "module_id": b.module_id}
            expires = int(time.time()) + 60
            signed = (
                f"ear-module-claim-v1\n{b.subject}\n{b.module_id}\n{operation}\n{expires}".encode(
                    "ascii"
                )
            )
            ticket = {
                "operation": operation,
                "expires": expires,
                "proof": hmac.new(
                    b.permit_token.get_secret_value().encode("ascii"), signed, hashlib.sha256
                ).hexdigest(),
            }
            req = {**ident, "ticket": ticket}
            if not _reserve(owner, key, operation):
                return "unknown"
            reserved = True
            _send(stream, req)
            reply = _recv(stream, timeout)
            status = reply.pop("status", None)
            if reply != {**ident, "operation": operation} or status not in _DONE:
                raise ValueError("uncertain module outcome")
            _reserve(owner, key, operation, release=True)
            return status
    except Exception:
        return "unknown" if reserved else "unavailable"


def serve(
    listener: socket.socket,
    *,
    subject: str,
    module_id: str,
    scheduler_uid: int,
    permit: Callable[[], bool],
    tick: Callable[[dict], Literal["idle", "done"]],
    stopping: Callable[[], bool],
) -> None:
    """Serial, foreground server loop for a deployment's fixed package entrypoint.

    The package binds its own AF_UNIX path. An exception (including callback
    failure after a real claim) sends NO acknowledgment and never reruns that
    operation; the host retains its fence. Do not log frames or credentials.
    """
    if listener.family != socket.AF_UNIX or os.geteuid() in (0, scheduler_uid):
        raise ValueError("dedicated unprivileged worker identity required")
    listener.settimeout(1)
    while not stopping():
        try:
            serve_once(
                listener,
                subject=subject,
                module_id=module_id,
                scheduler_uid=scheduler_uid,
                permit=permit,
                tick=tick,
            )
        except (ValueError, TimeoutError, ConnectionError):
            continue  # malformed, timeout or disconnected. Never re-invoke a callback.


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    subject: str = Field(pattern=_SUBJECT, max_length=32)
    module_id: str = Field(pattern=_ID, max_length=55)
    socket_path: Path
    scheduler_uid: int = Field(ge=1, strict=True)
    api_origin: str = Field(pattern=r"^http://127\.0\.0\.1:[1-9][0-9]{0,4}$")
    worker_token: SecretStr = Field(repr=False)

    @field_validator("socket_path", mode="before")
    @classmethod
    def canonical(cls, value):
        return Binding.canonical(value)

    @field_validator("worker_token")
    @classmethod
    def credential(cls, value):
        return Binding.credential(value)


def run_worker(config_path: Path, handler: str) -> None:
    # The service manager, NOT the host tick or a manifest, supplies the fixed
    # installed callable. Both import and execution are under this worker UID.
    store = PrivateSettingsFile(
        config_path, 8192, "worker_config_unavailable", trusted_parents=True
    )
    with store.locked(write=False) as fd:
        cfg = WorkerConfig.model_validate(_object(store.read(fd) or b""))
    uid = os.geteuid()
    gid = os.getegid()
    if (
        uid in (0, cfg.scheduler_uid)
        or os.getresuid() != (uid,) * 3
        or gid == 0
        or os.getresgid() != (gid,) * 3
        or set(os.getgroups()) - {gid}
    ):
        raise ValueError("worker requires a dedicated unprivileged identity")
    # A misconfigured service must fail before importing package code. The
    # deployment still needs network/mount/resource isolation; these checks
    # are not a sandbox or an assertion that the entire host is secure.
    fields = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
        if ":" in line
    )
    if fields["NoNewPrivs"].strip() != "1" or any(
        int(fields[k], 16) for k in ("CapInh", "CapPrm", "CapEff", "CapAmb", "CapBnd")
    ):
        raise ValueError("worker requires no capabilities and NoNewPrivileges")
    if not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*:[a-z][a-z0-9_]*", handler):
        raise ValueError("fixed installed package handler required")
    package, name = handler.split(":")
    tick = getattr(importlib.import_module(package), name)
    if not callable(tick):
        raise ValueError("invalid handler")

    def invoke(ticket: dict) -> Literal["idle", "done"]:
        state = tick(cfg, ticket)
        if type(state) is str and state == "idle":
            return "idle"
        if type(state) is str and state == "done":
            return "done"
        raise ValueError("uncertain package outcome")

    path = cfg.socket_path
    parent = path.parent.stat()
    if (
        path.parent.resolve(strict=True) != path.parent
        or parent.st_uid != uid
        or stat.S_IMODE(parent.st_mode) not in {0o700, 0o710, 0o750}
    ):
        raise ValueError("unsafe worker socket directory")
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # Never unlink an existing endpoint on startup. It may have an owner or
        # an uncertain job. A private RuntimeDirectory can be managed by systemd.
        old_mask = os.umask(0o177)
        try:
            listener.bind(str(path))
        finally:
            os.umask(old_mask)
        pin = path.lstat()
        try:
            path.chmod(0o660)
            listener.listen(4)
            serve(
                listener,
                subject=cfg.subject,
                module_id=cfg.module_id,
                scheduler_uid=cfg.scheduler_uid,
                permit=lambda: permitted(
                    cfg.api_origin, cfg.worker_token, cfg.subject, cfg.module_id
                ),
                tick=invoke,
                stopping=lambda: stopping,
            )
        finally:
            current = path.lstat()
            if (pin.st_dev, pin.st_ino) == (current.st_dev, current.st_ino):
                path.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="New offline ledger or isolated package worker, never a scheduler."
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--init-new-ledger", type=Path, metavar="OWNER_DIRECTORY")
    action.add_argument("--serve-config", type=Path, metavar="PRIVATE_WORKER_CONFIG")
    parser.add_argument("--handler", metavar="TRUSTED_PACKAGE:CALLABLE")
    args = parser.parse_args()
    if args.init_new_ledger and not args.handler:
        init_ledger(args.init_new_ledger)
    elif args.serve_config and args.handler:
        run_worker(args.serve_config, args.handler)
    else:
        parser.error("--handler is required only with --serve-config")
