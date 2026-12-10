"""Per-lane local JetStream process ownership, not an account-ready signal."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from ear_api.interaction_paths import _directory, _private, require_private_settings_root
from ear_api.private_settings import PrivateSettingsFile

if TYPE_CHECKING:
    from provision_accounts import Plan


class BrokerRefused(RuntimeError):
    """Safe diagnostic; never include a token, input document or broker output."""


def prepare_new_broker(pool: Path, plan: Plan) -> Path:
    """Materialize an existing, trusted account-runtime plan in a *separate* pool.

    The returned private config can be passed to stock nats-server -c. The pool
    must be a stable owner-controlled local filesystem outside live runtime trees.
    No probing, reuse, automatic recovery, secret issuance or account publication.
    """
    config = _configuration(pool, plan)
    lane = pool / plan.subject
    try:
        # Pin every directory component without following symlinks, reject
        # untrusted ancestors. Never chmod/adopt an existing lane, even if empty.
        with _directory(pool, trusted_parents=True) as parent:
            if not _private(os.fstat(parent)):
                raise BrokerRefused("unsafe private broker pool")
            os.mkdir(plan.subject, mode=0o700, dir_fd=parent)
            os.fsync(parent)
            flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
            with ExitStack() as stack:
                child = os.open(plan.subject, flags, dir_fd=parent)
                stack.callback(os.close, child)
                if not _private(os.fstat(child)):
                    raise BrokerRefused("unsafe private broker directory")
                os.mkdir("data", mode=0o700, dir_fd=child)
                data = os.open("data", flags, dir_fd=child)
                stack.callback(os.close, data)
                if not _private(os.fstat(data)):
                    raise BrokerRefused("unsafe private broker store")
                fd = os.open(
                    "server.conf",
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=child,
                )
                with os.fdopen(fd, "wb") as stream:
                    os.fchmod(fd, 0o600)  # Exclusively created by this invocation.
                    stream.write(config)
                    stream.flush()
                    os.fsync(fd)
                os.fsync(child)
    except (OSError, ValueError):
        # On uncertainty leave the new tree private and blocked; no overwrite
        # or cleanup based on guessed ownership/partial state.
        raise BrokerRefused("fresh private broker preparation refused") from None
    return lane / "server.conf"


def _configuration(pool: Path, plan: Plan) -> bytes:
    if (
        os.geteuid() == 0
        or pool.anchor != "/"
        or not pool.name
        or ".." in pool.parts
        or not str(pool).isprintable()
        or any(c in str(pool) for c in '"\\$')
    ):
        raise BrokerRefused("unsafe private broker pool")
    # Bound every substitution in the NATS configuration language, including
    # when a caller bypassed Plan validation with model_construct/model_copy.
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", plan.subject)
        or not re.fullmatch(r"[a-f0-9]{24}", plan.claim)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", plan.nats_token)
        or type(plan.nats_port) is not int
        or not 1024 <= plan.nats_port <= 65535
        or plan.nats_port in (plan.storage_port, plan.gateway_port)
    ):
        raise BrokerRefused("invalid private broker binding")
    lane = pool / plan.subject
    return (
        f'listen: "127.0.0.1:{plan.nats_port}"\n'
        f'server_name: "ear-{plan.claim}"\n'
        f'authorization {{ token: "{plan.nats_token}" }}\n'
        f'jetstream {{ store_dir: "{lane / "data"}", '
        "max_file_store: 64MB, max_memory_store: 8MB }\n"
        "debug: false\ntrace: false\n"
    ).encode()


def _binding(root: Path, plan: Plan) -> bytes:
    require_private_settings_root(root)
    require_private_settings_root(root / "data")

    def identity(path: Path):
        info = path.lstat()
        return [info.st_dev, info.st_ino]

    return json.dumps(
        {
            "version": 1,
            "claim": plan.claim,
            "subject": plan.subject,
            "fingerprint": plan.fingerprint,
            "root": identity(root),
            "data": identity(root / "data"),
        },
        sort_keys=True,
    ).encode()


@contextmanager
def managed_broker(binary: Path, pool: Path, control: Path, plan: Plan, *, resume: bool):
    """Own a foreground broker. Never use TCP reachability as evidence of ownership.

    Only for the trusted supervisor; the control directory is dedicated to THIS claim.
    Reconciliation must independently verify the stream and consumer before admission.
    """
    expected = _configuration(pool, plan)
    if not binary.is_absolute() or binary.resolve(strict=True) != binary or not binary.is_file():
        raise BrokerRefused("noncanonical broker executable")
    root = pool / plan.subject
    require_private_settings_root(control)
    require_private_settings_root(pool)
    if control.is_relative_to(pool) or pool.is_relative_to(control):
        raise BrokerRefused("overlapping control and store")
    receipt = PrivateSettingsFile(
        control / "binding.json", 1024, "invalid_broker", trusted_parents=True
    )
    conf = PrivateSettingsFile(root / "server.conf", 4096, "invalid_broker", trusted_parents=True)
    with _directory(control, trusted_parents=True) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        bound = receipt.read(fd)
        if bound is None:
            if resume or os.listdir(fd):
                raise BrokerRefused("missing broker receipt")
            prepare_new_broker(pool, plan)
            bound = _binding(root, plan)
            receipt.write(fd, bound)
        if _binding(root, plan) != bound:
            raise BrokerRefused("broker resource ownership mismatch")
        with conf.locked(write=False) as lane_fd:
            if conf.read(lane_fd) != expected:
                raise BrokerRefused("changed broker configuration")
        # A new private directory on every start prevents stale ports files after PID reuse.
        with (
            tempfile.TemporaryDirectory(prefix="listener-", dir=control) as report,
            subprocess.Popen(
                [binary, "-c", conf.path, "--ports_file_dir", report],
                cwd=root,
                env={},
                umask=0o077,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as child,
        ):
            try:
                ports = Path(report) / f"{binary.name}_{child.pid}.ports"
                deadline = time.monotonic() + 8
                while not ports.is_file():
                    if child.poll() is not None or time.monotonic() >= deadline:
                        raise BrokerRefused("broker failed before establishing its listener")
                    time.sleep(0.03)
                endpoint = f"nats://127.0.0.1:{plan.nats_port}"
                if (
                    json.loads(ports.read_bytes()) != {"nats": [endpoint]}
                    or child.poll() is not None
                ):
                    raise BrokerRefused("unexpected broker listener")
                yield child
                if child.poll() is not None:
                    raise BrokerRefused("broker exited unexpectedly")
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
                    raise BrokerRefused("broker shutdown was not clean") from None
