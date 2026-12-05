#!/usr/bin/env python3
"""One-shot mapped worker configuration; never execute or admit account work.

Fixed CLI (no arguments), private stdin: version=1, op=prepare/verify/probe/
unclaimed, subject, claim (omit for unclaimed). Optional configuration is ONLY
for prepare/verify, with exactly recording/extraction/writer stock JSON objects.
Fresh prepare requires it; replay/verify can instead read the receipted bytes.
The trusted host binds credentials, executables, ports and the subject to its
plan before sending this frame. This helper independently checks their shape,
shared origins, namespace and fixed worker-visible paths.

Launcher exposes /ear-c32/{resources,directory,policy,registry}; only prepare
gets resources RW. The layout helper already created and armed the spool.
Never construct RecordingIntake, reset it, project policy, open a socket or run
an executable here. Stock recording validation translates paths IN MEMORY to
this helper's resources view; emitted configs retain /ear-c32 worker paths.

worker-runtime.intent.json is durable BEFORE mkdir. Without the final receipt,
even an apparently complete set of dirs is UNKNOWN and must not be adopted.
Both files are retained. Exact replay is verification only, including after a
lost receipt-fsync acknowledgement. Directory pins use FULL st_mode and the
mapped UID/GID; only the trusted host translates these to host IDs. Publication
DTO verification remains the layout helper/host's responsibility, not a second
publication implementation here. Probe is only an eligibility snapshot; stock
worker preflight still owns Storage/offline checks and actual admission.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import stat
import sys
from pathlib import Path
from typing import Literal, Self

import mapped_lane_layout as layout
from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.models import load_json_object
from ear_api.private_settings import PrivateSettingsFile
from pydantic import BaseModel, ConfigDict, Field, model_validator

_ROOT = Path("/ear-c32")
_WORKER_ROOT = Path("/ear-c32")
_LIMIT = 32768
_ERROR = "mapped_worker_unavailable"
_ROOTS = ("resources", "directory", "policy", "registry")
_ADDED = (
    "recording-config",
    "scratch",
    "worker-policy",
    "extraction-config",
    "extraction-state",
    "gateway-journal",
    "gateway-writer",
)
_BASE = (*_ROOTS, "root", "spool", "blobs", "model-profile")
_FILES = (
    "recording-config/recording.json",
    "extraction-config/extraction.json",
    "extraction-config/binding.json",
    "gateway-writer/writer.json",
)
_INTENT = "worker-runtime.intent.json"
_RECEIPT = "worker-runtime.json"
_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class Configuration(_Strict):
    recording: dict = Field(repr=False)
    extraction: dict = Field(repr=False)
    writer: dict = Field(repr=False)


class GatewayProof(_Strict):
    """Only non-secret startup identity; carried on private pipes, never HTTP."""

    version: int = Field(ge=1, le=1)
    subject: str = Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")
    pid: int = Field(gt=1, le=2147483647)
    journal_device: int = Field(ge=0, le=9223372036854775807)
    journal_inode: int = Field(gt=0, le=9223372036854775807)


class WorkerRequest(_Strict):
    version: int = Field(ge=1, le=1)
    op: Literal["prepare", "verify", "probe", "unclaimed"]
    subject: str = Field(pattern=r"\A[a-z0-9][a-z0-9_-]{0,31}\z")
    claim: str | None = Field(default=None, pattern=r"\A[0-9a-f]{24}\z")
    configuration: Configuration | None = Field(default=None, repr=False)
    publication: dict | None = Field(default=None, repr=False)
    gateway_proof: GatewayProof | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def shape(self) -> Self:
        _require(
            (self.op == "unclaimed" and "claim" not in self.model_fields_set)
            or (self.op != "unclaimed" and self.claim is not None)
        )
        if "gateway_proof" in self.model_fields_set:
            _require(self.op == "verify" and self.gateway_proof is not None)
            assert self.gateway_proof is not None
            _require(self.gateway_proof.subject == self.subject)
        if "publication" in self.model_fields_set:
            _require(self.op == "verify" and self.publication is not None)
        if "configuration" in self.model_fields_set:
            _require(self.op in {"prepare", "verify"} and self.configuration is not None)
        return self


class WorkerUnavailable(RuntimeError):
    """No negative-effect or safe-to-retry assertion follows from this error."""


def _require(ok: bool) -> None:
    if not ok:
        raise WorkerUnavailable(_ERROR)


def _encode(document: dict) -> bytes:
    return (
        json.dumps(
            document, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        + "\n"
    ).encode("utf-8")


def _decode(raw: bytes) -> dict:
    # Unlike json.loads(bytes), do not silently accept UTF-16/32 on this pipe.
    return load_json_object(raw.decode("utf-8"), max_bytes=_LIMIT, authority=False)


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _store(path: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(path, _LIMIT, _ERROR, trusted_parents=True)


def _private(info: os.stat_result, *, directory: bool = False) -> None:
    _require((stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode))
    _require((info.st_uid, info.st_gid) == (os.geteuid(), os.getegid()))
    _require(stat.S_IMODE(info.st_mode) == (0o700 if directory else 0o600))
    if not directory:
        _require(info.st_nlink == 1)


def _pin(path: Path) -> list[int]:
    require_private_settings_root(path)
    with _directory(path, trusted_parents=True) as fd:
        info = os.fstat(fd)
        _private(info, directory=True)
        return [info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode]


def _pins(root: Path, subject: str, *, complete: bool) -> dict[str, list[int]]:
    lane = root / "resources" / subject
    paths = {name: root / name for name in _ROOTS}
    paths.update(root=lane, spool=lane / "spool", blobs=lane / "spool/blobs")
    paths["model-profile"] = lane / "model-profile"
    if complete:
        paths.update({name: lane / name for name in _ADDED})
    pins = {name: _pin(path) for name, path in paths.items()}
    _require(len({tuple(pin[:2]) for pin in pins.values()}) == len(pins))
    return pins


def _read(path: Path) -> bytes:
    with _store(path).locked(write=False) as fd:
        before = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        _private(before)
        _require(before.st_dev == os.fstat(fd).st_dev)
        raw = _store(path).read(fd)
        after = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        fields = (
            "st_dev",
            "st_ino",
            "st_uid",
            "st_gid",
            "st_mode",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
        _require(
            all(getattr(before, key) == getattr(after, key) for key in fields) and raw is not None
        )
    assert raw is not None
    return raw


def _write_new(path: Path, raw: bytes) -> None:
    """O_EXCL, including the receipt: never overwrite unknown partial evidence."""
    _require(len(raw) <= _LIMIT)
    with _directory(path.parent, trusted_parents=True) as directory:
        _private(os.fstat(directory), directory=True)
        fd = os.open(
            path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory
        )
        try:
            _private(os.fstat(fd))
            with os.fdopen(os.dup(fd), "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            os.close(fd)
        os.fsync(directory)


def _origin(value: object) -> str:
    _require(type(value) is str)
    assert isinstance(value, str)
    _require(re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{3,4}", value) is not None)
    port = int(value.rsplit(":", 1)[1])
    _require(1024 <= port <= 65535 and value == f"http://127.0.0.1:{port}")
    return value


def _configuration(config: Configuration, root: Path, subject: str, *, fresh: bool) -> None:
    """Validate stock settings without construction, process launch or remote I/O."""
    import mapped_extraction as extraction
    from ear_adapter import native_worker_cli as native
    from ear_llm_gateway.account_profile import validate_model_base_url

    recording, worker, writer = config.recording, config.extraction, config.writer
    for field, name in (
        ("spool_root", "spool"),
        ("scratch_dir", "scratch"),
        ("module_state_dir", "worker-policy"),
    ):
        _require(recording.get(field) == str(_WORKER_ROOT / name))
    lane = root / "resources" / subject
    translated = recording | {
        "spool_root": str(lane / "spool"),
        # Pure stock parsing before mkdir: validate all fields/executables using
        # the existing private spool as scratch. Actual dirs are pinned below.
        "scratch_dir": str(lane / ("spool" if fresh else "scratch")),
        "module_state_dir": str(lane / "worker-policy"),
    }
    native_settings = native._settings_bytes(_encode(translated))
    settings = extraction.mvp_worker.Settings.model_validate(worker, strict=True)
    _require(
        settings.module == "extraction"
        and settings.consumer == extraction.CONSUMER
        and settings.journal_namespace == subject
        and settings.state_dir == str(_WORKER_ROOT / "extraction-state")
        and settings.model == "default"
        and settings.schedule is None
        and settings.max_jobs_per_tick == settings.max_events_per_tick == 1
        and settings.managed_recording_notes is not None
        and settings.managed_recording_notes.adapter_version == native_settings.version
    )
    _require(
        set(writer)
        == {
            "version",
            "subject",
            "storage_url",
            "gateway_port",
            "storage_token",
            "approved_base_urls",
        }
    )
    _require(type(writer["version"]) is int and writer["version"] == 1)
    _require(writer["subject"] == subject)
    port = writer["gateway_port"]
    _require(type(port) is int and 1024 <= port <= 65535)
    storage = _origin(recording["storage_url"])
    _require(_origin(worker["storage_url"]) == _origin(writer["storage_url"]) == storage)
    gateway = _origin(worker["gateway_url"])
    _require(gateway == f"http://127.0.0.1:{port}" and gateway != storage)
    _require(
        type(writer["storage_token"]) is str and bool(_TOKEN.fullmatch(writer["storage_token"]))
    )
    bases = writer["approved_base_urls"]
    _require(type(bases) is list and 1 <= len(bases) <= 32)
    _require(all(type(base) is str for base in bases) and len(set(bases)) == len(bases))
    for base in bases:
        validate_model_base_url(base)
    # No credential of any of the three roles can be smuggled into offline argv.
    for token in (recording["storage_token"], worker["storage_token"], writer["storage_token"]):
        _require(
            all(
                token not in arg
                for arg in (
                    *native_settings.command,
                    native_settings.ffmpeg,
                    native_settings.ffprobe,
                )
            )
        )


def _documents(config: Configuration, subject: str, pins: dict[str, list[int]]) -> dict[str, bytes]:
    import mapped_extraction as extraction

    worker, notes = config.extraction, config.extraction["managed_recording_notes"]
    binding = extraction.ExtractionBinding(
        version=1,
        subject=subject,
        storage_url=worker["storage_url"],
        gateway_url=worker["gateway_url"],
        storage_token=worker["storage_token"],
        rule_id=notes["rule_id"],
        adapter_version=notes["adapter_version"],
        directory_device=pins["directory"][0],
        directory_inode=pins["directory"][1],
        state_device=pins["extraction-state"][0],
        state_inode=pins["extraction-state"][1],
    )
    return dict(
        zip(
            _FILES,
            (
                _encode(config.recording),
                _encode(worker),
                _encode(
                    binding.model_dump(mode="json") | {"storage_token": worker["storage_token"]}
                ),
                _encode(config.writer),
            ),
            strict=True,
        )
    )


def _intent(request: WorkerRequest, config: Configuration, pins: dict[str, list[int]]) -> bytes:
    return _encode(
        {
            "version": 1,
            "subject": request.subject,
            "claim": request.claim,
            "configuration_sha256": _digest(_encode(config.model_dump())),
            "pins": {name: pins[name] for name in _BASE},
        }
    )


def _receipt(
    request: WorkerRequest,
    config: Configuration,
    pins: dict[str, list[int]],
    documents: dict[str, bytes],
) -> bytes:
    return _encode(
        {
            "version": 1,
            "subject": request.subject,
            "claim": request.claim,
            "configuration_sha256": _digest(_encode(config.model_dump())),
            "intent_sha256": _digest(_intent(request, config, pins)),
            "pins": pins,
            "files": {name: _digest(raw) for name, raw in documents.items()},
        }
    )


def _verify_gateway_journal(lane: Path, proof: GatewayProof) -> None:
    """Readonly inode attestation, not a second Journal owner or recovery writer."""
    root = lane / "gateway-journal"
    with _directory(root, trusted_parents=True) as directory:
        _private(os.fstat(directory), directory=True)
        receipt = _decode(_read(root / "journal.receipt.json"))
        lock = _decode(_read(root / "gateway.lock"))
        binding = {"version": 1, "subject": proof.subject}
        _require(lock == binding)
        lock_info = os.stat("gateway.lock", dir_fd=directory, follow_symlinks=False)
        _private(lock_info)
        fd = os.open("journal.sqlite3", os.O_RDONLY | _FLAGS, dir_fd=directory)
        try:
            info = os.fstat(fd)
            _private(info)
            identity = [info.st_dev, info.st_ino]
            _require(info.st_dev == os.fstat(directory).st_dev)
            _require(info.st_size >= 100 and os.read(fd, 16) == b"SQLite format 3\x00")
            _require(identity == [proof.journal_device, proof.journal_inode])
            parent = os.fstat(directory)
            _require(
                receipt
                == binding
                | {
                    "directory": [parent.st_dev, parent.st_ino],
                    "lock": [lock_info.st_dev, lock_info.st_ino],
                    "database": identity,
                }
            )
            current = os.stat("journal.sqlite3", dir_fd=directory, follow_symlinks=False)
            _private(current)
            _require([current.st_dev, current.st_ino] == identity)
        finally:
            os.close(fd)


def _verify(root: Path, request: WorkerRequest) -> dict[str, list[int]]:
    lane = root / "resources" / request.subject
    assert request.claim is not None
    layout._verify(
        lane, layout.LaneRequest(version=1, subject=request.subject, claim=request.claim)
    )
    pins = _pins(root, request.subject, complete=True)
    documents = {name: _read(lane / name) for name in _FILES}
    saved = Configuration(
        recording=_decode(documents[_FILES[0]]),
        extraction=_decode(documents[_FILES[1]]),
        writer=_decode(documents[_FILES[3]]),
    )
    _configuration(saved, root, request.subject, fresh=False)
    _require(documents == _documents(saved, request.subject, pins))
    if request.configuration is not None:
        _require(_encode(request.configuration.model_dump()) == _encode(saved.model_dump()))
    _require(_read(lane / _INTENT) == _intent(request, saved, pins))
    _require(_read(lane / _RECEIPT) == _receipt(request, saved, pins, documents))
    _require(_pins(root, request.subject, complete=True) == pins)
    if request.gateway_proof is not None:
        _verify_gateway_journal(lane, request.gateway_proof)
    if request.publication is not None:
        _require(
            _read(root / "registry" / (request.subject + ".json")) == _encode(request.publication)
        )
    return pins


def _prepare(root: Path, request: WorkerRequest) -> None:
    lane = root / "resources" / request.subject
    assert request.claim is not None
    # Validate the stock, already armed layout FIRST. No spool constructor/arm.
    layout._verify(
        lane, layout.LaneRequest(version=1, subject=request.subject, claim=request.claim)
    )
    pins = _pins(root, request.subject, complete=False)
    _require(request.configuration is not None)
    assert request.configuration is not None
    _configuration(request.configuration, root, request.subject, fresh=True)
    # lexists: dangling symlinks and partial receipts are NOT absence.
    _require(not any(os.path.lexists(lane / name) for name in (*_ADDED, _INTENT, _RECEIPT)))
    _require(not os.path.lexists(root / "registry" / (request.subject + ".json")))
    directory = AccountDirectory(root / "directory/accounts.json")
    with directory._file.locked(write=False) as fd:
        entry = directory._find(directory._read(fd), request.subject)
        _require((entry.state, entry.initialization) == ("active", "pending"))
        _write_new(lane / _INTENT, _intent(request, request.configuration, pins))
        with _directory(lane, trusted_parents=True) as parent:
            for name in _ADDED:
                os.mkdir(name, mode=0o700, dir_fd=parent)
            os.fsync(parent)
        complete = _pins(root, request.subject, complete=True)
        _require({name: complete[name] for name in _BASE} == pins)
        documents = _documents(request.configuration, request.subject, complete)
        for name, raw in documents.items():
            _write_new(lane / name, raw)
        _write_new(lane / _RECEIPT, _receipt(request, request.configuration, complete, documents))


def _run(root: Path, request: WorkerRequest) -> dict:
    # Same resources inode flock as the layout helper. No lock file is created;
    # read-side operations work on RO binds and never need a projection write.
    for name in _ROOTS:
        _pin(root / name)
    require_disjoint_settings((), None, tuple(root / name for name in _ROOTS), ())
    with _store(root / "resources/.worker").locked(write=request.op == "prepare"):
        if request.op == "unclaimed":
            with _store(root / "registry/.worker").locked(write=False):
                _require(not os.path.lexists(root / "resources" / request.subject))
                _require(not os.path.lexists(root / "registry" / (request.subject + ".json")))
            return {"status": "unclaimed"}
        lane = root / "resources" / request.subject
        if request.op == "prepare" and not os.path.lexists(lane / _RECEIPT):
            _prepare(root, request)
        pins = _verify(root, request)
        if request.op == "probe":
            from ear_api.account_module_controls import AccountModuleControls
            from ear_api.module_manifests import discover_installed_modules

            catalog = discover_installed_modules()
            policy = AccountModuleControls(root / "policy", request.subject, catalog).snapshot()
            state = AccountDirectory(root / "directory/accounts.json").runtime_status(
                request.subject
            )
            enabled = policy.enabled("recording_upload") and state == ("active", "ready")
            return {"status": "ready" if enabled else "disabled"}
        return {"status": "prepared" if request.op == "prepare" else "verified", "pins": pins}


def run(root: Path, request: WorkerRequest) -> dict:
    """Trusted local entry; failures expose no paths/config/errors, only unknown."""
    try:
        return _run(root, request)
    except Exception:
        return {"status": "unknown"}


def _posture(root: Path, operation: str) -> None:
    _require(sys.platform == "linux")
    _require(os.getresuid() == (10001,) * 3 and os.getresgid() == (10001,) * 3)
    _require(os.getgroups() == [])
    with open("/proc/self/status") as status:
        fields = dict(line.rstrip().split(":", 1) for line in status)
    _require(fields["NoNewPrivs"].strip() == "1")
    _require(
        not any(int(fields[key], 16) for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh"))
    )
    for name in _ROOTS:
        with _directory(root / name, trusted_parents=True) as fd:
            _private(os.fstat(fd), directory=True)
            expected_ro = name != "resources" or operation != "prepare"
            _require(bool(os.fstatvfs(fd).f_flag & os.ST_RDONLY) == expected_ro)


def _timeout(_signum: int, _frame: object) -> None:
    # A missing reply cannot establish that a prepare had no effect.
    os._exit(1)


def main() -> int:
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    result = {"status": "unknown"}
    os.umask(0o077)
    signal.signal(signal.SIGALRM, _timeout)
    signal.alarm(10)
    try:
        _require(len(sys.argv) == 1)
        request = WorkerRequest.model_validate(_decode(sys.stdin.buffer.read(_LIMIT + 1)))
        _posture(_ROOT, request.op)
        result = run(_ROOT, request)
    except Exception:
        pass
    finally:
        signal.alarm(0)
        logging.disable(previous)
    print(json.dumps(result, separators=(",", ":")), flush=True)
    return int(result["status"] == "unknown")


if __name__ == "__main__":
    if "EAR_FIXED_HELPER_PROOF" in os.environ:
        from warm_mapped_helpers import worker_entry

        raise SystemExit(worker_entry(main, ("mapped_extraction", "ear_adapter.native_worker_cli")))
    raise SystemExit(main())
