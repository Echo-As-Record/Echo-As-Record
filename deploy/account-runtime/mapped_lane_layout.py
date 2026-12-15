"""One-shot C32 layout and publication in the API's mapped filesystem view."""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import stat
import sys
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ear_api import dynamic_accounts as dynamic
from ear_api.account_directory import AccountDirectory
from ear_api.directory_primitives import decode_json_object
from ear_api.interaction_paths import _directory, require_private_settings_root
from ear_api.private_settings import PrivateSettingsFile
from pydantic import BaseModel, ConfigDict, Field, SecretStr

if TYPE_CHECKING:
    from ear_api.multiuser import MultiuserSettings

_REQUEST_LIMIT = 1024
_UNAVAILABLE = "mapped_layout_unavailable"
_MAPPED_ID = 10001
_DB = "intake.sqlite3"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
Operation = Literal["prepare", "verify", "publish"]


class LayoutError(RuntimeError):
    """Do not repair unknown on-disk state; recover it with the trusted operator."""


class LaneRequest(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)
    version: int = Field(ge=1, le=1)
    subject: str = Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")
    claim: str = Field(pattern=r"\A[0-9a-f]{24}\z")


class BlankRequest(LaneRequest):
    blank: Literal[True]


class PublishRequest(LaneRequest):
    storage_port: int = Field(ge=1024, le=65535)
    binding_token: SecretStr = Field(repr=False)
    storage_token: SecretStr = Field(repr=False)


def _fail() -> LayoutError:
    return LayoutError(_UNAVAILABLE)


def _encode(document: dict) -> bytes:
    return (
        json.dumps(document, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def _store(path: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(path, dynamic._FILE_LIMIT, _UNAVAILABLE, trusted_parents=True)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _private_dir(path: Path) -> tuple[int, int]:
    require_private_settings_root(path)
    with _directory(path, trusted_parents=True) as fd:
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
            os.geteuid(),
            os.getegid(),
            0o700,
        ):
            raise _fail()
        return _identity(info)


def _private_file(path: Path, *, optional: bool = False) -> tuple[int, int] | None:
    info = dynamic._check_file(path, optional=optional)
    if info is None:
        return None
    if info.st_gid != os.getegid():
        raise _fail()
    return _identity(info)


def _cutover(spool: Path) -> tuple[tuple[int, int], int]:
    # Stock intake uses DELETE here. A read-only open must not create/repair
    # SQLite, run a migration, or arm/advance the existing watermark.
    path = spool / _DB
    identity = _private_file(path)
    assert identity is not None
    _private_file(spool / (_DB + "-journal"), optional=True)
    if any(os.path.lexists(spool / (_DB + suffix)) for suffix in ("-wal", "-shm")):
        raise _fail()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone() not in {(2,), (3,)} or db.execute(
            "PRAGMA journal_mode"
        ).fetchone() != ("delete",):
            raise _fail()
        tables = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' "
            "AND name IN ('jobs', 'source_bindings', 'audio_cutover')"
        ).fetchall()
        if len(tables) != 3:
            raise _fail()
        db.execute(
            "SELECT seq,id,collection_channel_id,digest,size,kind,media,started_at,ended_at,"
            "state,attempts,ready_at,error,result FROM jobs LIMIT 0"
        )
        db.execute(
            "SELECT collection_channel_id,source,source_id,job_id FROM source_bindings LIMIT 0"
        )
        rows = db.execute("SELECT singleton, skip_through FROM audio_cutover LIMIT 2").fetchall()
        if len(rows) != 1 or rows[0][0] != 1 or type(rows[0][1]) is not int or rows[0][1] < 0:
            raise _fail()
    if _private_file(path) != identity:
        raise _fail()
    return identity, rows[0][1]


def _layout(root: Path, request: LaneRequest) -> bytes:
    spool, profile = root / "spool", root / "model-profile"
    identities = [_private_dir(path) for path in (root, spool, spool / "blobs", profile)]
    _private_file(profile / "profile.json", optional=True)
    database, cutover = _cutover(spool)
    return _encode(
        {
            "version": 1,
            "subject": request.subject,
            "claim": request.claim,
            "inodes": [*identities, database],
            "cutover": cutover,
        }
    )


def _verify(root: Path, request: LaneRequest) -> None:
    receipt = _store(root / "layout.json")
    _private_file(receipt.path)
    with receipt.locked(write=False) as fd:
        if receipt.read(fd) != _layout(root, request):
            raise _fail()
        # Also finish a receipt write that may have lost its directory-fsync ack.
        os.fsync(fd)


def verify_blank_files(root: Path, *, mapped: bool) -> None:
    """No historical upload, profile, writer call or published artifact may be offered."""
    _private_dir(root)
    spool = root / "spool"
    journal = root / ("gateway-journal" if mapped else "gateway")
    for folder in (
        spool,
        spool / "blobs",
        root / "model-profile",
        journal,
        root / "extraction-state",
    ):
        _private_dir(folder)
    if (
        any((spool / "blobs").iterdir())
        or any((root / "model-profile").iterdir())
        or any((root / "extraction-state").iterdir())
    ):
        raise _fail()
    for file, tables in (
        (spool / _DB, ("jobs", "source_bindings")),
        (journal / "journal.sqlite3", ("calls",)),
    ):
        before = _private_file(file)
        for suffix in ("-wal", "-shm", "-journal"):
            _private_file(file.with_name(file.name + suffix), optional=True)
        with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if file == spool / _DB:
                # Empty tables alone do not make an old spool usable by a new owner.
                if db.execute("PRAGMA user_version").fetchone() not in {(2,), (3,)}:
                    raise _fail()
                for table in tables:
                    if "collection_channel_id" not in {
                        row[1] for row in db.execute(f"PRAGMA table_info({table})")
                    }:
                        raise _fail()
            if any(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in tables):
                raise _fail()
        if before != _private_file(file):
            raise _fail()


def _prepare(
    store: AccountDirectory,
    target: PrivateSettingsFile,
    root: Path,
    resources_fd: int,
    request: LaneRequest,
) -> None:
    from ear_adapter.recording_intake import RecordingIntake

    # Same lifecycle flock as the API; only local I/O. No creation for a stale
    # or withdrawn request, and no adoption of an existing subject path.
    with store._file.locked(write=False) as fd:
        if store._physical_status(store._read(fd), request.subject) != ("active", "pending"):
            raise _fail()
        with target.locked(write=False) as fd:
            if target.read(fd) is not None:
                raise _fail()
        os.mkdir(request.subject, 0o700, dir_fd=resources_fd)
        os.fsync(resources_fd)
        _private_dir(root)
        os.mkdir(root / "model-profile", 0o700)
        # This is the *only* call to the stock constructor/arm. A crash before
        # the receipt leaves an unknown layout (even if an armed DB exists).
        spool = RecordingIntake(root / "spool")
        spool.arm_new_uploads()
        data = _layout(root, request)
        receipt = _store(root / "layout.json")
        with receipt.locked(write=True) as fd:
            if receipt.read(fd) is not None:
                raise _fail()
            receipt.write(fd, data)


def _dto(settings: MultiuserSettings, root: Path, request: PublishRequest) -> bytes:
    front, storage = (
        request.binding_token.get_secret_value(),
        request.storage_token.get_secret_value(),
    )
    if not _TOKEN.fullmatch(front) or not _TOKEN.fullmatch(storage):
        raise _fail()
    return _encode(
        {
            "version": 1,
            "account": {
                "public_origin": settings.presentation_settings().public_origin,
                "storage_url": f"http://127.0.0.1:{request.storage_port}",
                "recording_intake_owner": request.subject,
                "recording_intake_root": str(root / "spool"),
                "bindings": [
                    {
                        "subject": request.subject,
                        "role": "user",
                        "token": front,
                        "storage_token": storage,
                    }
                ],
            },
            "model_profile_file": str(root / "model-profile/profile.json"),
        }
    )


def _check_registry(
    registry: dynamic.DynamicAccounts,
    target: PrivateSettingsFile,
    fd: int,
    binding: dynamic.DynamicBinding,
) -> None:
    # DynamicAccounts.view takes its own flock; never nest it. Apply the stock
    # decoder and constraints to this snapshot *under the publication lock*.
    keys = set(binding.keys)
    if not keys.isdisjoint(registry._reserved):
        raise _fail()
    with os.scandir(fd) as entries:
        for entry in entries:
            match = dynamic._FILE_NAME.fullmatch(entry.name)
            if match is None:
                if not dynamic._TEMP_NAME.fullmatch(entry.name):
                    raise _fail()
                continue
            if entry.name == target.path.name:
                continue
            path = target.path.parent / entry.name
            _private_file(path)
            raw = _store(path).read(fd)
            deny: set[bytes] = set()
            if raw is None or (other := registry._decode(match[1], raw, deny)) is None:
                raise _fail()
            if not keys.isdisjoint((other.listener, *deny)):
                raise _fail()


def _publish(
    settings: MultiuserSettings,
    store: AccountDirectory,
    target: PrivateSettingsFile,
    root: Path,
    resources: Path,
    request: PublishRequest,
) -> None:
    static_gps = tuple(
        dynamic._digest(token.get_secret_value())
        for account in settings.accounts
        if (token := account.location_upload_storage_token) is not None
    )
    static_bindings = tuple(
        dynamic._digest(token.get_secret_value())
        for account in settings.accounts
        for binding in account.bindings
        for token in (binding.token, binding.storage_token)
        if token is not None
    )
    registry = dynamic.DynamicAccounts(
        target.path.parent,
        resources,
        settings.accounts,
        static_bindings + static_gps,
        shared=settings.presentation_settings() if settings.managed_accounts_only else None,
    )
    data = _dto(settings, root, request)
    binding = registry._decode(request.subject, data, set())
    if binding is None:
        raise _fail()
    registry.validate_resources(request.subject, binding, cold=True)

    # Operate on the real AccountDirectory CAS, not a projection or RPC ack.
    # Readers may see an atomic descriptor first, but only active+ready admits.
    with store._file.locked(write=True) as lifecycle_fd:
        state = store._read(lifecycle_fd)
        lifecycle, initialization = store._physical_status(state, request.subject)
        if lifecycle != "active" or initialization not in ("pending", "ready"):
            raise _fail()
        if any(
            digest.hex() in account.issued
            for account in state.accounts
            for digest in binding.digests
        ):
            raise _fail()
        with target.locked(write=True) as registry_fd:
            previous = target.read(registry_fd)
            if previous != data and (previous is not None or initialization == "ready"):
                raise _fail()
            _private_file(target.path, optional=previous is None)
            _check_registry(registry, target, registry_fd, binding)
            if previous is None:
                target.write(registry_fd, data)
            else:
                os.fsync(registry_fd)
            if initialization == "pending":
                if not store._finish_physical(lifecycle_fd, state, request.subject, ready=True):
                    raise _fail()
            else:
                os.fsync(lifecycle_fd)


def run(settings: MultiuserSettings, operation: Operation, request: LaneRequest) -> str:
    """Trusted local interface; publish only after the host has verified the same lane."""
    directory = settings.account_directory_file
    registry = settings.managed_runtime_directory
    resources = settings.managed_runtime_resources_directory
    if settings.mode != "production" or directory is None or registry is None or resources is None:
        raise _fail()
    if operation not in ("prepare", "verify", "publish") or (
        isinstance(request, PublishRequest) != (operation == "publish")
    ):
        raise _fail()
    if isinstance(request, BlankRequest) and operation != "verify":
        raise _fail()
    if any(
        binding.subject == request.subject
        for account in settings.accounts
        for binding in account.bindings
    ):
        raise _fail()
    for path in (directory.parent, registry, resources):
        _private_dir(path)
    store = AccountDirectory(directory)
    target = _store(registry / (request.subject + ".json"))
    root = resources / request.subject
    # Independent of the host's owner/slot locks. Serialize mapped writers on
    # the resources inode without creating a lock file or exposing the slot.
    with _store(resources / ".layout").locked(write=True) as fd:
        if operation == "prepare" and not os.path.lexists(root):
            _prepare(store, target, root, fd, request)
        _verify(root, request)
        if isinstance(request, BlankRequest):
            with store._file.locked(write=False) as directory_fd:
                state = store._read(directory_fd)
                if request.subject in {a.subject for a in state.accounts}:
                    raise _fail()
                if store._physical_status(state, request.subject) != ("active", "ready"):
                    raise _fail()
                verify_blank_files(root, mapped=True)
        if isinstance(request, PublishRequest):
            _publish(settings, store, target, root, resources, request)
            return "ready"
        return "prepared" if operation == "prepare" else "verified"


def _timeout(_signal: int, _frame: object) -> None:
    # No response is not a negative acknowledgment. Reread exact state.
    os._exit(1)


def main() -> int:
    # Fixed argv: operation and the protected API config path, never credentials.
    # The bounded request travels only on the trusted launcher's private pipe.
    status = "unavailable"
    os.umask(0o077)
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(10)
    try:
        if (
            len(sys.argv) != 3
            or os.getresuid() != (_MAPPED_ID,) * 3
            or os.getresgid() != (_MAPPED_ID,) * 3
            or os.getgroups()
        ):
            raise _fail()
        operation = sys.argv[1]
        if operation == "purge":
            # Filesystem audit only, after request/worker drain. Ordinary helper timings stay fixed.
            signal.alarm(120)
        if operation not in ("prepare", "verify", "publish", "purge"):
            raise _fail()
        config = Path(sys.argv[2])
        if not config.is_absolute() or not config.name or config.resolve(strict=True) != config:
            raise _fail()
        raw = decode_json_object(
            sys.stdin.buffer.read(_REQUEST_LIMIT + 1), max_bytes=_REQUEST_LIMIT
        )
        model = (
            PublishRequest
            if operation == "publish"
            else BlankRequest
            if operation == "verify" and "blank" in raw
            else LaneRequest
        )
        from ear_api.cli import _load_config
        from ear_api.multiuser import MultiuserSettings

        settings = MultiuserSettings.model_validate(_load_config(str(config)))
        if operation == "purge":
            from mapped_purge import Request
            from mapped_purge import run as purge

            # Even a trusted config must not redirect cleanup to a rootfs path that
            # was not mounted by the dedicated selector. Legacy arbitrary roots block.
            if settings.managed_materials_directory not in (None, Path("/ear-c32/materials")):
                raise _fail()
            if settings.managed_materials_directory is not None and not any(
                m.point == settings.managed_materials_directory for m in dynamic._mounts().values()
            ):
                raise _fail()
            status = purge(settings, Request.model_validate(raw))
        else:
            status = run(settings, operation, model.model_validate(raw))
    except Exception:
        # Neither config, request, paths, credentials nor exception detail cross stdio.
        pass
    finally:
        signal.alarm(0)
    print(json.dumps({"status": status}, separators=(",", ":")))
    return int(status == "unavailable")


if __name__ == "__main__":
    if "EAR_FIXED_HELPER_PROOF" in os.environ:
        from warm_mapped_helpers import worker_entry

        raise SystemExit(worker_entry(main, ("ear_api.cli", "ear_api.multiuser")))
    raise SystemExit(main())
