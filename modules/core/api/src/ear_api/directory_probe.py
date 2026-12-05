"""Read-only lifecycle projection for the verified host probe, never an HTTP route."""

from __future__ import annotations

import re
from pathlib import Path

from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError
from ear_api.interaction_paths import require_private_settings_root

_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


def probe_listing(directory_file: Path, operation: str) -> dict:
    """Same limited projections as the directory helper; never return entry objects."""
    try:
        require_private_settings_root(directory_file.parent)
        store = AccountDirectory(directory_file)
        if operation == "pending_initializations":
            rows = store.pending_initializations()
        elif operation == "snapshot":
            with store._file.locked(write=False) as directory:
                rows = [
                    (a.subject, a.state, a.initialization) for a in store._read(directory).accounts
                ]
        else:
            return {"v": 1, "error": "invalid"}
        return {"v": 1, "op": operation, "result": rows}
    except (GatewayError, OSError, ValueError):
        return {"v": 1, "error": "unavailable"}


def probe_status(directory_file: Path, subject: str) -> dict:
    """The caller supplies the *validated API config's* path, never one from the request.

    Keep this read inside the live API identity/mount view. This is a per-call read,
    not a lease or an authorization for later work. Preserve the directory worker's
    versioned, bounded response and its missing-subject vs unavailable distinction.
    No exception text, credentials, whole directory entries or files cross the pipe.
    """
    if type(subject) is not str or not _SUBJECT.fullmatch(subject):
        return {"v": 1, "error": "invalid"}
    try:
        require_private_settings_root(directory_file.parent)
        state, initialization = AccountDirectory(directory_file).runtime_status(subject)
        return {"v": 1, "op": "runtime_status", "result": [state, initialization]}
    except GatewayError as exc:
        return {"v": 1, "error": "not_found" if exc.status == 404 else "unavailable"}
    except (OSError, ValueError):
        return {"v": 1, "error": "unavailable"}
