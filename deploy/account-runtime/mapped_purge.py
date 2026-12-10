"""API-UID erasure for a revoked managed account, under the authoritative drain fence.

Only the digest crosses the private pipe. The manifest is local, never interpreted as a
list of paths to remove: each name comes from a fixed account scope or a fresh dirfd walk.
A crash can leave a subset of the captured objects, but cannot authorize a replacement.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import time
from contextlib import ExitStack, contextmanager
from typing import Literal

from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import _directory, _mounts, _require_no_nested_mounts
from ear_api.private_settings import PrivateSettingsFile
from mapped_lane_layout import LaneRequest, _encode, _fail, _private_dir, _verify
from pydantic import BaseModel, ConfigDict, Field


class Request(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    version: Literal[1]
    action: Literal["capture", "remove", "absent"]
    logical: str = Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")
    physical: str = Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")
    revision: int = Field(strict=True, gt=0)
    claim: str | None = Field(default=None, pattern=r"\A[0-9a-f]{24}\z")
    binding_digest: str | None = Field(default=None, pattern=r"\A[0-9a-f]{64}\z")
    storage_port: int | None = Field(default=None, ge=1024, le=65535)
    digest: str | None = Field(default=None, pattern=r"\A[0-9a-f]{64}\z")


_FLAGS = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
_LIMIT = 16 << 20  # Never silently truncate an inventory; too large needs separate handling.


def _need(condition):
    if not condition:
        raise _fail()


def _hash(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def _opened(fd, name, flags):
    handle = os.open(name, _FLAGS | flags, 0o600, dir_fd=fd)
    try:
        yield handle
    finally:
        os.close(handle)


def _pin(info):
    mode = info.st_mode
    _need((info.st_uid, info.st_gid) == (os.geteuid(), os.getegid()))
    _need(not stat.S_IMODE(mode) & 0o7077)
    if stat.S_ISDIR(mode):
        _need(stat.S_IMODE(mode) == 0o700)
        return [info.st_dev, info.st_ino, mode]
    _need(stat.S_ISREG(mode) and info.st_nlink == 1)
    return [info.st_dev, info.st_ino, mode, info.st_size, info.st_ctime_ns]


def _tree(fd, name, key, out, *, prior=None, remove=False, top_device=None, parents=()):
    # No path from a saved manifest or caller is passed to a filesystem operation.
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    pin = _pin(info)
    _need(info.st_dev == top_device)
    _need(prior is None or prior.get(key) == pin)
    _need(len(out) < 131072)  # explicit per-intent transient memory bound, no silent truncation
    out[key] = pin
    directory = stat.S_ISDIR(info.st_mode)
    with _opened(fd, name, os.O_DIRECTORY if directory else 0) as child:
        _need(_pin(os.fstat(child)) == pin)
        if directory:
            for leaf in os.listdir(child):
                yield from _tree(
                    child,
                    leaf,
                    key + "/" + leaf,
                    out,
                    prior=prior,
                    remove=remove,
                    top_device=top_device,
                    parents=(*parents, (fd, name, pin)),
                )
        else:
            # Includes collector locks and SQLite files. Caller has drained API, sidecar,
            # worker and host service admissions; an unexpected flock also vetoes erasure.
            fcntl.flock(child, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _need(_pin(os.stat(name, dir_fd=fd, follow_symlinks=False)) == pin)
        if remove:
            if directory:
                # A single directory fsync persists all child unlinks, even a partially
                # completed previous pass. Never hold the global lifecycle lock for it.
                yield ("sync", child, None, None, None, ())
            yield ("unlink", fd, name, directory, pin, parents)


def _scan(scopes, fds, *, prior=None, guard=None):
    out = {}
    with ExitStack() as batch:
        active = False
        count = 0
        until = 0.0
        for role, root, name, directory in scopes:
            fd = fds[root]
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            _need(stat.S_ISDIR(info.st_mode) == directory)
            actions = _tree(
                fd,
                name,
                role,
                out,
                prior=prior,
                remove=guard is not None,
                top_device=os.fstat(fd).st_dev,
            )
            for op, parent, leaf, folder, expected, parents in actions:
                if op == "sync":
                    batch.close()
                    active = False
                    os.fsync(parent)
                    continue
                if guard is None or prior is None or not isinstance(leaf, str):
                    raise _fail()
                if not active or count >= 64 or time.monotonic() >= until:
                    if active:
                        batch.close()
                        time.sleep(0.012)  # let a waiting directory writer enter (10 ms poll)
                    batch.enter_context(guard())
                    active = True
                    count = 0
                    until = time.monotonic() + 0.035
                # An opened dirfd survives a rename. Never unlink from an original
                # directory that has since been moved under a different account.
                for ancestor_fd, basename, pin in parents:
                    _need(_pin(os.stat(basename, dir_fd=ancestor_fd, follow_symlinks=False)) == pin)
                _need(_pin(os.stat(leaf, dir_fd=parent, follow_symlinks=False)) == expected)
                (os.rmdir if folder else os.unlink)(leaf, dir_fd=parent)
                count += 1
            batch.close()
            active = False
    return out


def _ownership(settings, req, resources, registry, registry_fd, materials, names, snapshot):
    if req.claim is None:
        _need(
            req.logical == req.physical and req.binding_digest is None and req.storage_port is None
        )
        _need("descriptor" not in snapshot and "resource" not in snapshot)
    else:
        _need(req.binding_digest is not None and req.storage_port is not None)
        _need("descriptor" in snapshot and "resource" in snapshot)
        _verify(
            resources / req.physical, LaneRequest(version=1, subject=req.physical, claim=req.claim)
        )
        # Pin the actual descriptor to the host's private Plan, not just a filename.
        target = PrivateSettingsFile(
            registry / (req.physical + ".json"), 65536, "unavailable", trusted_parents=True
        )
        raw = target.read(registry_fd)
        if raw is None:
            raise _fail()
        dto = json.loads(raw)
        account = dto["account"]
        (binding,) = account["bindings"]
        root = resources / req.physical
        _need(set(dto) == {"version", "account", "model_profile_file"} and dto["version"] == 1)
        _need(
            set(account)
            == {
                "public_origin",
                "storage_url",
                "recording_intake_owner",
                "recording_intake_root",
                "bindings",
            }
        )
        _need(set(binding) == {"subject", "role", "token", "storage_token"})
        _need(account["public_origin"] == settings.presentation_settings().public_origin)
        _need(account["storage_url"] == f"http://127.0.0.1:{req.storage_port}")
        _need(
            account["recording_intake_owner"] == req.physical
            and account["recording_intake_root"] == str(root / "spool")
        )
        _need(dto["model_profile_file"] == str(root / "model-profile/profile.json"))
        _need(binding["subject"] == req.physical and binding["role"] == "user")
        _need(_hash(binding["token"].encode()) == req.binding_digest)
    if materials is not None:
        import sqlite3
        from contextlib import closing

        from ear_materials import Inbox

        for i, owner in enumerate(names):
            if f"materials{i}" in snapshot:
                lane = materials / owner
                _need(set(os.listdir(lane)) <= {"inbox", "result-readers.json"})
                # A foreign inbox must be untouched even if SQLite would create a WAL
                # index, checkpoint or perform hot-journal recovery. Verify only a
                # drained main file with the module's exact schema and binding.
                _need(os.listdir(lane / "inbox") == ["materials.sqlite3"])
                inbox = Inbox._bound(lane / "inbox", owner)
                url = inbox._path.as_uri() + "?mode=ro&immutable=1"
                with closing(sqlite3.connect(url, uri=True)) as db:
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("PRAGMA query_only=ON")
                    inbox._verify_bound(db)


def run(settings, req: Request) -> str:
    directory = settings.account_directory_file
    policy = settings.account_module_settings_directory
    registry = settings.managed_runtime_directory
    resources = settings.managed_runtime_resources_directory
    materials = settings.managed_materials_directory
    _need(
        settings.mode == "production" and settings.managed_accounts_only and not settings.accounts
    )
    _need(None not in (directory, policy, registry, resources))
    names = list(dict.fromkeys([req.logical, req.physical]))
    # Module workers/third-party stores require their own drain and ownership proof.
    _need(not any(w.subject in names for w in settings.managed_module_callers))
    _need(not settings.managed_module_grants)
    if req.physical != req.logical:
        import re

        _need(re.fullmatch(r"earslot_[0-9a-f]{24}", req.physical))
    scopes = [
        ("descriptor", registry, req.physical + ".json", False),
        ("resource", resources, req.physical, True),
    ]
    for i, owner in enumerate(names):
        for j, leaf in enumerate(
            (
                f"account-{owner}.json",
                f"extensions.account-{owner}.json",
                f".runtime-{owner}-collect_librechat.lock",
                f".runtime-{owner}-legacy_ear.lock",
                f"manual.account-{owner}.json",
            )
        ):
            scopes.append((f"policy{i}-{j}", policy, leaf, False))
        if materials is not None:
            scopes.append((f"materials{i}", materials, owner, True))
    roots = list(dict.fromkeys([resources, registry, policy] + ([materials] if materials else [])))
    _need(len(roots) == (4 if materials else 3) and directory.parent not in roots)
    mounts = _mounts()
    for root in [directory.parent, *roots]:
        _private_dir(root)
        _require_no_nested_mounts(root, mounts)
    marker = PrivateSettingsFile(
        policy / (".purge-" + req.logical + ".json"),
        _LIMIT,
        "purge_unavailable",
        trusted_parents=True,
    )
    with ExitStack() as stack:
        # The removed subject never becomes reusable. Serialise just this account,
        # *not* registry, policy or lifecycle while traversing a large recording spool.
        fds = {r: stack.enter_context(_directory(r, trusted_parents=True)) for r in roots}
        authority = AccountDirectory(directory)
        if req.claim is None:
            _need(
                authority.purge_initialization(req.logical, req.physical, req.revision)
                in {"uninitialized", "pending"}
            )
        pins = {str(r): list(_private_dir(r)) for r in roots}

        @contextmanager
        def guard():
            with authority.purge_guard(req.logical, req.physical, req.revision) as valid:
                _need(
                    valid
                    and all(
                        list(_private_dir(r)) == pin
                        for r, pin in ((r, pins[str(r)]) for r in roots)
                    )
                )
                yield

        with guard():
            lease = stack.enter_context(
                _opened(fds[policy], ".purge-" + req.logical + ".lock", os.O_CREAT)
            )
            inode = os.fstat(lease)
            _need(
                _pin(inode)[2:] == [stat.S_IFREG | 0o600, 0, inode.st_ctime_ns]
                and inode.st_dev == os.fstat(fds[policy]).st_dev
            )
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.fsync(fds[policy])

        def save(record):
            data = _encode(record)
            with guard():
                marker.write(fds[policy], data)

        # A logical alias cannot have a second resource lane or descriptor of its own.
        if req.logical != req.physical:
            _need(
                not os.path.lexists(registry / (req.logical + ".json"))
                and not os.path.lexists(resources / req.logical)
            )
        key = [req.logical, req.physical, req.claim]
        raw = marker.read(fds[policy])
        if raw is not None:
            # Finish any landed marker replacement whose directory-fsync ack was lost.
            os.fsync(fds[policy])
        if raw is None:
            _need(req.action == "capture" and req.digest is None)
            initial = _scan(scopes, fds)
            _ownership(settings, req, resources, registry, fds[registry], materials, names, initial)
            _need(initial == _scan(scopes, fds))  # reject changes during the ownership proof
            digest = _hash(
                _encode(
                    {"identity": key, "roots": pins, "original": initial, "revision": req.revision}
                )
            )
            data = {
                "identity": key,
                "roots": pins,
                "original": initial,
                "revision": req.revision,
                "digest": digest,
                "phase": "captured",
            }
            save(data)
            return digest
        else:
            data = json.loads(raw)
            _need(
                data["identity"] == key
                and data["roots"] == pins
                and data["revision"] <= req.revision
            )
            digest = data["digest"]
        _need(
            req.digest == digest
            or (
                req.action in {"capture", "absent"}
                and req.digest is None
                and (req.action == "capture" or req.claim is None)
            )
        )
        if data["phase"] == "done":
            _need(not _scan(scopes, fds))
            with guard():
                return digest if req.action == "capture" else "absent"
        prior = data["original"]
        _need(
            _hash(
                _encode(
                    {
                        "identity": key,
                        "roots": pins,
                        "original": prior,
                        "revision": data["revision"],
                    }
                )
            )
            == digest
        )
        current = _scan(scopes, fds, prior=prior)
        if data["phase"] == "captured":
            _need(current == prior)
        else:
            _need(data["phase"] == "removing")
        if req.action == "capture":
            with guard():
                return digest
        _need(req.action == "remove")  # absence without a durable completion receipt is not proof
        data["phase"] = "removing"
        save(data)
        _scan(scopes, fds, prior=prior, guard=guard)
        _need(not _scan(scopes, fds))
        # Also confirm top-level entries already absent on resuming an interrupted unlink.
        for fd in fds.values():
            os.fsync(fd)
        del data["original"]  # erase names as well as contents, retain only an opaque proof.
        data["phase"] = "done"
        save(data)
        return "absent"
