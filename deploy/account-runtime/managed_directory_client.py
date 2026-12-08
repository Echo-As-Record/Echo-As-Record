"""Host-side lifecycle adapter; never reads the account store on the host.

This is deliberately not a runtime_admission context manager. Snapshots and
runtime_status cannot replace the lock held through the native recording grant.
"""

from __future__ import annotations

import hashlib
import os
import re
import selectors
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Literal, NamedTuple

from ear_api.directory_pages import DIRECTORY_BYTES, PAGE_ROWS, encoded
from ear_api.upstream import GatewayError
from managed_directory_worker import (
    INITIALIZATIONS,
    REPLY_LIMIT,
    REQUEST_LIMIT,
    STATES,
    VERSION,
    frame,
    unframe,
    valid_subject,
)

_UNAVAILABLE = "account_directory_unavailable"
_LOCAL_PATH = re.compile(r"/[A-Za-z0-9_./-]+")
_TIMEOUT = 8.0


class ProjectionChanged(RuntimeError):
    """A read-only projection changed between validated frames; no partial result is usable."""


class Lifecycle(NamedTuple):
    subject: str
    state: str
    initialization: str


def _path_arg(path: Path) -> str:
    # Protect the Docker mount CSV and unix:// address syntax as well as argv.
    if not _LOCAL_PATH.fullmatch(str(path)) or ".." in path.parts:
        raise ValueError("invalid managed directory launch path")
    return str(path)


def _status(result: object) -> tuple[str, str]:
    if (
        type(result) is not list
        or len(result) != 2
        or result[0] not in STATES
        or result[1] not in INITIALIZATIONS
    ):
        raise GatewayError(503, _UNAVAILABLE)
    return result[0], result[1]


def _many(result: object) -> list:
    if type(result) is not list:
        raise GatewayError(503, _UNAVAILABLE)
    return result


class ManagedDirectoryClient:
    def __init__(self, launcher: Sequence[str]) -> None:
        """Use an already trusted fixed launcher (network isolated outside the protocol).

        In production use for_docker or an equivalent operator-controlled
        sandbox, not a launcher from an API request or a lane. Stdout must be
        private; do not log or wrap the pipes with a transcript recorder.
        """
        if (
            isinstance(launcher, str | bytes)
            or not launcher
            or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in launcher)
            or not Path(launcher[0]).is_absolute()
        ):
            raise ValueError("invalid managed directory launcher")
        self._argv = tuple(launcher)
        self._check_target: Callable[[], None] | None = None

    @classmethod
    def for_docker(
        cls,
        *,
        image_id: str,
        account_file: Path,
        socket: Path | None = None,
        mode: Literal["system", "octopus-rootless"] = "system",
    ) -> ManagedDirectoryClient:
        """Pin a local image and explicit daemon in the *same* UID mapping as API.

        The default uses an explicit system socket. On Octopus use the fixed,
        validated rootless target; a socket override is not accepted in that mode.
        The caller must verify the API's mapping and exact private bind source,
        and install the reviewed worker where it is stable and readable by the
        mapped UID. A successful helper call does not validate the API's mount.
        """
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise ValueError("need a pinned local API image ID")
        source = _path_arg(account_file.parent)
        destination = "/managed-directory"
        script = _path_arg(Path(__file__).resolve().with_name("managed_directory_worker.py"))
        container_file = _path_arg(Path(destination) / account_file.name)
        check_target = None
        if mode == "system" and socket is not None:
            docker, endpoint = "/usr/bin/docker", _path_arg(socket)
        elif mode == "octopus-rootless" and socket is None:
            from provision_local import _broker_target, _check_octopus_target

            target = _broker_target("octopus-rootless")
            if target.client is None:
                raise RuntimeError("missing Octopus Docker client")
            docker, endpoint = _path_arg(target.client), _path_arg(target.socket)
            check_target = partial(_check_octopus_target, target)
        else:
            raise ValueError("invalid managed directory Docker mode or socket")
        launch = cls(
            (
                docker,
                "--config",
                "/proc/self/fd",
                "--host",
                "unix://" + endpoint,
                "run",
                "--rm",
                "-i",
                "--pull=never",
                "--network=none",
                "--ipc=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--no-healthcheck",
                "--log-driver=none",
                "--user=10001:10001",
                "--entrypoint=/app/.venv/bin/python",
                "--mount",
                f"type=bind,src={source},dst={destination},bind-propagation=rprivate",
                "--mount",
                f"type=bind,src={script},dst=/managed_directory_worker.py,readonly",
                image_id,
                "-I",
                "-B",
                "/managed_directory_worker.py",
                container_file,
            )
        )
        launch._check_target = check_target
        return launch

    def _exchange(self, data: bytes) -> bytes:
        if len(data) > REQUEST_LIMIT:
            raise ValueError("oversized directory request")
        deadline = monotonic() + _TIMEOUT
        proc = subprocess.Popen(
            self._argv,
            cwd="/",
            env={},
            close_fds=True,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            # One small frame into a fresh pipe; EOF ends the request. No command
            # data enters argv or env. Never buffer unbounded child output.
            with proc.stdin:
                if proc.stdin.write(data) != len(data):
                    raise ValueError("short directory request")
            reply = bytearray()
            with proc.stdout, selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    if (
                        not selector.select(max(0, deadline - monotonic()))
                        or monotonic() >= deadline
                    ):
                        raise TimeoutError
                    chunk = os.read(proc.stdout.fileno(), REPLY_LIMIT + 1 - len(reply))
                    if not chunk:
                        break
                    reply.extend(chunk)
                    if len(reply) > REPLY_LIMIT:
                        raise ValueError("oversized directory reply")
            if proc.wait(timeout=max(0, deadline - monotonic())) != 0 or monotonic() >= deadline:
                raise ValueError("directory worker failed")
            return bytes(reply)
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=0.2)

    def _call(self, op: str, **args: object) -> object:
        try:
            if self._check_target is not None:
                self._check_target()
            raw = self._exchange(frame({"v": VERSION, "op": op, **args}))
            if self._check_target is not None:
                self._check_target()
            reply = unframe(raw, REPLY_LIMIT)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass
        else:
            if type(reply.get("v")) is int and reply["v"] == VERSION:
                if reply.keys() == {"v", "op", "result"} and reply["op"] == op:
                    return reply["result"]
                if reply == {"v": VERSION, "error": "not_found"} and op == "runtime_status":
                    raise GatewayError(404, "account_not_found")
        raise GatewayError(503, _UNAVAILABLE)

    def _listing(self, op: str):
        result = self._call(op)
        if type(result) is not dict or "rows" not in result:
            return result  # legacy shape, still bounded by the frame reader
        rows = []
        size = 2  # compact JSON array brackets; source projection is smaller than the store
        digest, total = result.get("digest"), result.get("total")
        if (
            type(digest) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(total) is not int
            or not PAGE_ROWS < total <= DIRECTORY_BYTES
        ):
            raise GatewayError(503, _UNAVAILABLE)
        while True:
            if (
                type(result) is not dict
                or result.keys() != {"digest", "total", "rows"}
                or result["digest"] != digest
                or type(result["total"]) is not int
                or result["total"] != total
                or type(result["rows"]) is not list
                or len(result["rows"]) != min(PAGE_ROWS, total - len(rows))
            ):
                raise GatewayError(503, _UNAVAILABLE)
            chunk = result["rows"]
            size += len(encoded(chunk)) - 2 + bool(rows)
            if size > DIRECTORY_BYTES:
                raise GatewayError(503, _UNAVAILABLE)
            rows.extend(chunk)
            if len(rows) == total:
                break
            result = self._call(op, cursor=f"{len(rows)}.{digest}")
            if type(result) is dict and result.keys() == {"changed"} and result["changed"] is True:
                raise ProjectionChanged
        if hashlib.sha256(encoded(rows)).hexdigest() != digest:
            raise GatewayError(503, _UNAVAILABLE)
        if op == "slot_bindings":
            bindings = {}
            for pair in rows:
                if (
                    type(pair) is not list
                    or len(pair) != 2
                    or type(pair[0]) is not str
                    or pair[0] in bindings
                ):
                    raise GatewayError(503, _UNAVAILABLE)
                bindings[pair[0]] = pair[1]
            return bindings
        return rows

    def snapshot(self) -> tuple[Lifecycle, ...]:
        rows = _many(self._listing("snapshot"))
        result = []
        seen = set()
        for row in rows:
            if type(row) is not list or len(row) != 3:
                raise GatewayError(503, _UNAVAILABLE)
            subject, *status = row
            if not valid_subject(subject) or subject in seen:
                raise GatewayError(503, _UNAVAILABLE)
            seen.add(subject)
            result.append(Lifecycle(subject, *_status(status)))
        # An initialized directory always contains at least one active admin.
        if not any(row.state == "active" for row in result):
            raise GatewayError(503, _UNAVAILABLE)
        return tuple(result)

    def next_pending_purge(self) -> tuple[str, str, int] | None:
        row = self._call("next_pending_purge")
        if row is None:
            return None
        if type(row) is not list or len(row) != 3:
            raise GatewayError(503, _UNAVAILABLE)
        subject, physical, revision = row
        if not (
            valid_subject(subject)
            and not re.fullmatch(r"earslot_[a-f0-9]{24}", subject)
            and valid_subject(physical)
            and (subject == physical or re.fullmatch(r"earslot_[a-f0-9]{24}", physical))
            and type(revision) is int
            and revision > 0
        ):
            raise GatewayError(503, _UNAVAILABLE)
        return subject, physical, revision

    def purge_initialization(self, subject: str, physical: str, revision: int) -> str | None:
        status = self._call(
            "purge_initialization", subject=subject, physical=physical, revision=revision
        )
        if status is not None and status not in INITIALIZATIONS:
            raise GatewayError(503, _UNAVAILABLE)
        return status

    def finish_purge(
        self, subject: str, *, physical: str, expected_revision: int, success: bool
    ) -> bool:
        result = self._call(
            "finish_purge",
            subject=subject,
            physical=physical,
            revision=expected_revision,
            success=success,
        )
        if type(result) is not bool:
            raise GatewayError(503, _UNAVAILABLE)
        return result

    def standby_slot(self) -> tuple[str, str] | None:
        result = self._call("standby_slot")
        if result is None:
            return None
        if (
            type(result) is not list
            or len(result) != 2
            or not isinstance(result[0], str)
            or not re.fullmatch(r"earslot_[a-f0-9]{24}", result[0])
            or result[1] not in ("building", "prepared", "blocked")
        ):
            raise GatewayError(503, _UNAVAILABLE)
        return result[0], result[1]

    def reserve_slot(self) -> str | None:
        result = self._call("reserve_slot")
        if result is None:
            return None  # An ordinary signup won the directory write-lock race.
        if not isinstance(result, str) or not re.fullmatch(r"earslot_[a-f0-9]{24}", result):
            raise GatewayError(503, _UNAVAILABLE)
        return result

    def slot_bindings(self) -> dict[str, str]:
        result = self._listing("slot_bindings")
        if (
            type(result) is not dict
            or not all(
                re.fullmatch(r"earslot_[a-f0-9]{24}", k)
                and valid_subject(v)
                and not re.fullmatch(r"earslot_[a-f0-9]{24}", v)
                for k, v in result.items()
            )
            or len(result) != len(set(result.values()))
        ):
            raise GatewayError(503, _UNAVAILABLE)
        return result

    def offer_slot(self, subject: str, proof: str, *, ttl_seconds: int, boot_id: str) -> bool:
        result = self._call(
            "offer_slot", subject=subject, proof=proof, ttl=ttl_seconds, boot=boot_id
        )
        if type(result) is not bool:
            raise GatewayError(503, _UNAVAILABLE)
        return result

    def withdraw_slot_offer(self, subject: str) -> bool:
        result = self._call("withdraw_slot_offer", subject=subject)
        if type(result) is not bool:
            raise GatewayError(503, _UNAVAILABLE)
        return result

    def pending_initializations(self) -> tuple[str, ...]:
        rows = _many(self._listing("pending_initializations"))
        if not all(map(valid_subject, rows)) or len(set(rows)) != len(rows):
            raise GatewayError(503, _UNAVAILABLE)
        return tuple(rows)

    def runtime_status(self, subject: str) -> tuple[str, str]:
        if not valid_subject(subject):
            raise GatewayError(422, "invalid_input")
        return _status(self._call("runtime_status", subject=subject))

    def finish_initialization(self, subject: str, *, ready: bool) -> bool:
        """CAS active/pending only. A transport failure is an unknown outcome.

        Reread before recovery; do not infer a negative ack or replay blindly.
        Killing the Docker CLI does not certify that its container stopped.
        """
        if not valid_subject(subject) or type(ready) is not bool:
            raise GatewayError(422, "invalid_input")
        result = self._call("finish_initialization", subject=subject, ready=ready)
        if type(result) is not bool:
            raise GatewayError(503, _UNAVAILABLE)
        return result
