"""One-time, operator-side bootstrap for the portable account directory (Linux).

Not an API startup fallback. The HTTP process never needs the handoff directory.
The installer owns the three stable private roots; restart is verify-only.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import secrets
import sys
from pathlib import Path

from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import GatewayError
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile

_MARKER = ".ear-portable-instance-v1"


def _file(path: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(path, 4096, "portable_bootstrap_failed", trusted_parents=True)


def _write(path: Path, data: bytes) -> None:
    file = _file(path)
    with file.locked(write=True) as fd:
        if file.read(fd) is not None:
            raise ValueError("refusing to overwrite an existing file")
        file.write(fd, data)


def _read(path: Path) -> bytes | None:
    file = _file(path)
    with file.locked(write=False) as fd:
        return file.read(fd)


def installation_port(config: Path, first_port: int) -> int:
    """Recover only the original native identity port; initialize still checks every byte."""
    raw = _read(config)
    if raw is None:
        return first_port
    settings = MultiuserSettings.model_validate_json(raw)
    origin = settings.server.public_origin if settings.server else ""
    match = re.fullmatch(r"http://127\.0\.0\.1(?::([1-9][0-9]{0,4}))?", origin)
    if not match:
        raise ValueError("invalid portable baseline")
    return int(match[1] or 80)


def initialize(data: Path, config: Path, handoff: Path, port: int) -> None:
    if not 1 <= port <= 65535 or config.name != "api.json" or handoff.name != "owner.json":
        raise ValueError("invalid portable layout or port")
    roots = (data, config.parent, handoff.parent)
    for root in roots:
        require_private_settings_root(root)
    require_disjoint_settings((), None, roots, ())
    accounts = data / "identity" / "accounts.json"
    origin = "http://127.0.0.1" + (f":{port}" if port != 80 else "")
    settings = dict(
        mode="production",
        managed_accounts_only=True,
        account_directory_only=True,
        server={"public_origin": origin},
        accounts=[],
        account_directory_file=str(accounts),
    )
    payload = (json.dumps(settings, sort_keys=True) + "\n").encode()
    directory = AccountDirectory(accounts)
    with _directory(data, trusted_parents=True) as root_fd:
        fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker_file = _file(data / _MARKER)
        marker = marker_file.read(root_fd)
        if marker is not None:
            if (
                not re.fullmatch(rb"[0-9a-f]{32}\n", marker)
                or _read(config.parent / _MARKER) != marker
                or _read(handoff.parent / _MARKER) != marker
                or _read(config) != payload
            ):
                raise ValueError("inconsistent installation; restore the matching roots")
            MultiuserSettings.model_validate(settings)
            directory.runtime_snapshot()  # marker + identity file intact; no bearer required
            return  # operator may have transferred/removed the original credential
        if any(any(root.iterdir()) for root in roots):
            raise ValueError("not a fresh installation; refusing to adopt or reset state")
        accounts.parent.mkdir(mode=0o700)
        MultiuserSettings.model_validate(settings)
        marker = (secrets.token_hex(16) + "\n").encode()
        _write(config.parent / _MARKER, marker)
        _write(handoff.parent / _MARKER, marker)
        owner = directory.bootstrap(subject="owner")
        _write(
            handoff,
            (
                json.dumps(
                    {
                        "subject": owner.account.subject,
                        "credential": owner.credential.get_secret_value(),
                    }
                )
                + "\n"
            ).encode(),
        )
        _write(config, payload)
        marker_file.write(root_fd, marker)  # last: incomplete first starts never re-issue


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "config", "handoff"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    try:
        initialize(args.data, args.config, args.handoff, args.port)
    except (OSError, ValueError, GatewayError):
        print(
            "Portable bootstrap refused: check paths, permissions, port and matching state. "
            "For a new install use three empty private directories; do not clear existing data.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
