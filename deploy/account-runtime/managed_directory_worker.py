"""One-shot stdio worker. The trusted launcher supplies the account file and isolation.

Only lifecycle projections and the existing initialization CAS cross this boundary.
The same directory (not a file bind or a copy) is shared with AccountDirectory in
API. Run in its UID mapping and mount only that private directory read/write.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
from pathlib import Path

from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError, decode_json_object
from ear_api.interaction_paths import require_private_settings_root

VERSION = 1
REQUEST_LIMIT = 256
REPLY_LIMIT = 24 * 1024
MAX_SUBJECTS = 256
SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
STATES = ("active", "disabled", "removed")
INITIALIZATIONS = ("uninitialized", "pending", "ready", "blocked")
_FIELDS = {
    "snapshot": {"v", "op"},
    "pending_initializations": {"v", "op"},
    "runtime_status": {"v", "op", "subject"},
    "finish_initialization": {"v", "op", "subject", "ready"},
}


def frame(message: dict) -> bytes:
    return json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


def unframe(raw: bytes, limit: int) -> dict:
    if len(raw) > limit or not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        raise ValueError("invalid directory frame")
    return decode_json_object(raw.decode("ascii"), max_bytes=limit)


def valid_subject(value: object) -> bool:
    return isinstance(value, str) and SUBJECT.fullmatch(value) is not None


def _request(raw: bytes) -> dict:
    data = unframe(raw, REQUEST_LIMIT)
    version, op = data.get("v"), data.get("op")
    if (
        type(version) is not int
        or version != VERSION
        or not isinstance(op, str)
        or data.keys() != _FIELDS.get(op)
        or ("subject" in data and not valid_subject(data["subject"]))
        or ("ready" in data and type(data["ready"]) is not bool)
    ):
        raise ValueError("invalid directory request")
    return data


def _handle(path: Path, request: dict) -> dict:
    op = request["op"]
    if not path.is_absolute() or not path.name or ".." in path.parts:
        raise ValueError("invalid account directory path")
    require_private_settings_root(path.parent)
    store = AccountDirectory(path)
    if op == "snapshot":
        # No public bulk lifecycle API yet. Keep the private read in this
        # process and explicitly project; never serialize the underlying entries.
        with store._file.locked(write=False) as directory:
            result = [
                (a.subject, a.state, a.initialization) for a in store._read(directory).accounts
            ]
    elif op == "pending_initializations":
        result = store.pending_initializations()
    elif op == "runtime_status":
        result = store.runtime_status(request["subject"])
    elif op == "finish_initialization":
        result = store.finish_initialization(request["subject"], ready=request["ready"])
    else:
        raise ValueError("unsupported directory operation")
    return {"v": VERSION, "op": op, "result": result}


def _deadline(_signum, _frame) -> None:
    # Explicit handler also works if the launcher makes the worker container PID 1.
    # A CAS interrupted at or after replace must be read back; never retry it here.
    os._exit(1)


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGALRM, _deadline)
    signal.alarm(5)
    try:
        request = _request(sys.stdin.buffer.read(REQUEST_LIMIT + 1))
    except (OSError, ValueError):
        reply = {"v": VERSION, "error": "invalid"}
    else:
        try:
            reply = _handle(Path(sys.argv[1]), request)
        except GatewayError as exc:
            code = (
                "not_found"
                if request["op"] == "runtime_status" and exc.status == 404
                else "unavailable"
            )
            reply = {"v": VERSION, "error": code}
        except Exception:
            # Never echo input, paths, exceptions, or the contents of the store.
            reply = {"v": VERSION, "error": "unavailable"}
    data = frame(reply)
    if len(data) > REPLY_LIMIT:
        return 1
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    if "EAR_FIXED_HELPER_PROOF" in os.environ:
        from warm_mapped_helpers import worker_entry

        raise SystemExit(worker_entry(main))
    raise SystemExit(main())
