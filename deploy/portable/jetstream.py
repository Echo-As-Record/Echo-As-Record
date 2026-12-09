"""Prepare one fresh private broker, not a service manager or an account-ready signal."""

from __future__ import annotations

import os
import re
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING

from ear_api.interaction_paths import _directory, _private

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
    config = (
        f'listen: "127.0.0.1:{plan.nats_port}"\n'
        f'server_name: "ear-{plan.claim}"\n'
        f'authorization {{ token: "{plan.nats_token}" }}\n'
        f'jetstream {{ store_dir: "{lane / "data"}", '
        "max_file_store: 64MB, max_memory_store: 8MB }\n"
        "debug: false\ntrace: false\n"
    ).encode()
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
