"""Private, foreground PostgreSQL lifecycle for the trusted native supervisor.

Not a personal runtime: only the account provisioner should receive this connection.
The caller supplies a new or matching private root and the existing instance marker.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import signal
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.private_settings import PrivateSettingsFile
from psycopg.conninfo import make_conninfo


def _system_id(bin_root: Path, data: Path, env: dict[str, str]) -> str:
    output = subprocess.check_output(
        [bin_root / "pg_controldata", data], env=env, text=True, timeout=10
    )
    match = re.search(r"^Database system identifier:\s*([0-9]{1,20})$", output, re.MULTILINE)
    if match is None:
        raise ValueError("cannot identify private PostgreSQL cluster")
    return match[1]


@contextmanager
def open_cluster(bundle: Path, root: Path, instance: str) -> Iterator[str]:
    """Start a new or verified cluster. Never adopt, reset, or terminate a foreign PID."""
    if os.getuid() == 0 or not re.fullmatch(r"[a-f0-9]{32}", instance):
        raise ValueError("private PostgreSQL requires an instance identity and non-root owner")
    if any(k.startswith("PG") for k in os.environ):
        raise ValueError("run the cluster manager with a clean database environment")
    require_private_settings_root(root)
    bin_root = bundle / "bin"
    data, sockets = root / "pgdata", root / "run"
    short = len(os.fsencode(sockets / ".s.PGSQL.5432")) >= 108 or any(
        c in str(sockets) for c in ',"\\'
    )
    env = {"PATH": "", "LC_ALL": "C", "TZ": "UTC", "LD_LIBRARY_PATH": str(bundle / "lib")}
    receipt = PrivateSettingsFile(
        root / "cluster.json", 1024, "invalid_cluster", trusted_parents=True
    )
    password = PrivateSettingsFile(
        root / "admin.pass", 128, "invalid_cluster", trusted_parents=True
    )
    with _directory(root, trusted_parents=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = receipt.read(fd)
        if record is None and os.listdir(fd):
            raise ValueError("partial private cluster; refusing to initialize over existing files")
        if record is None:
            secret = secrets.token_urlsafe(32).encode() + b"\n"
            password.write(fd, secret)
            sockets.mkdir(mode=0o700)
            subprocess.run(
                [
                    bin_root / "initdb",
                    "-D",
                    data,
                    "--no-clean",
                    "--locale=C",
                    "--encoding=UTF8",
                    "-A",
                    "scram-sha-256",
                    "-U",
                    "postgres",
                    f"--pwfile={password.path}",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                check=True,
                timeout=120,
            )
            identity = _system_id(bin_root, data, env)
            receipt.write(fd, json.dumps({"instance": instance, "system_id": identity}).encode())
        else:
            require_private_settings_root(data)
            require_private_settings_root(sockets)
            identity = _system_id(bin_root, data, env)
            if json.loads(record) != {"instance": instance, "system_id": identity}:
                raise ValueError("private cluster identity mismatch")
        secret = password.read(fd)
        if secret is None or not re.fullmatch(rb"[A-Za-z0-9_-]{43}\n", secret):
            raise ValueError("private cluster credential missing or invalid")
        # Never start a competing postmaster or unlink an endpoint to recover. An
        # unclean orphan must be reconciled by the outer supervisor before retrying.
        if any(sockets.iterdir()) or (data / "postmaster.pid").exists():
            raise ValueError("private PostgreSQL process or stale endpoint requires reconciliation")
        # PostgreSQL creates sockets after chdir(PGDATA). Clients run in this
        # supervisor process, whose private root stays pinned for its lifetime.
        # No shared /tmp socket, symlink or CWD change is needed for long XDG paths.
        listen = "../run" if short else str(sockets)
        dsn = make_conninfo(
            host=f"/proc/self/fd/{fd}/run" if short else str(sockets),
            port=5432,
            dbname="postgres",
            user="postgres",
            password=secret.decode().strip(),
        )
        with subprocess.Popen(
            [
                bin_root / "postgres",
                "-D",
                data,
                "-c",
                "listen_addresses=",
                "-c",
                "port=5432",
                "-c",
                f'unix_socket_directories="{listen}"',
                "-c",
                "unix_socket_permissions=0700",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        ) as child:
            try:
                deadline = time.monotonic() + 35
                while child.poll() is None and time.monotonic() < deadline:
                    try:
                        with psycopg.connect(dsn, connect_timeout=2) as conn:
                            result = conn.execute(
                                "SELECT system_identifier::text, current_user, "
                                "current_setting('listen_addresses') FROM pg_control_system()"
                            ).fetchone()
                    except psycopg.OperationalError:
                        time.sleep(0.1)
                        continue
                    if result != (identity, "postgres", "") or child.poll() is not None:
                        raise ValueError("private database readiness identity mismatch")
                    break
                else:
                    raise RuntimeError("private PostgreSQL did not become ready")
                yield dsn
            finally:
                if child.poll() is None:
                    child.send_signal(signal.SIGINT)  # fast, clean shutdown of our own process
                    try:
                        child.wait(timeout=25)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait(timeout=5)
                        raise RuntimeError("private PostgreSQL shutdown was not clean") from None
