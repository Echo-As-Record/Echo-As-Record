#!/usr/bin/env python3
"""Retained-account execution, never provisioning, rearming or history replay.

Local execution uses the protected original recording_config bytes (normalized
only to a stdin frame), original spool/cutoff and stock Publisher. The installed
sibling ear-native-worker --scheduled-once is the ONLY worker entrypoint; neither
CLI arguments nor an API caller can select it. Recognition argv remain exactly
those in the hash-pinned operator config, not user settings. The caller owns the
durable shared slot and smoke lease for the entire synchronous call. Claimed,
unknown and lost exchanges must keep those leases until explicit reconciliation.
All legacy dispatchers must be withdrawn before this exclusive owner is enabled.
Protected configs and pinned directory entries must remain operator-stable while
in use; local exact binding is not a hostile-filesystem or offline sandbox.

Exact role binds required for a future effectful target selector:
* API config: /ear-c32/api-config/api.json, bindings:
  /ear-c32/existing/bindings.json, authoritative directory:
  /ear-c32/directory/accounts.json and /ear-c32/policy: RO directories.
  Directory must be the SAME inode used by the API (runtime_admission flock).
* recording_config: RO at its ORIGINAL pinned absolute path, never rewritten.
* spool: RW at config.spool_root, containing the pinned intake.sqlite3,
  worker.lock and blobs; do not individually RO-bind DB/lock/blobs over it.
* scratch: RW at config.scratch_dir; worker-policy: RW directory at
  config.module_state_dir for atomic v3 projection (stock worker reads it).
  Both must already exist, owner-private and disjoint from authority, retained
  resources and every other account's execution directories. No mkdir fallback.
* storage/extraction configs, extraction state, Gateway/profile resources: RO;
  recognition/decoder executables: reviewed immutable release, not writable binds.
  Offline socket/peer attestation and original Storage reachability remain release
  prerequisites, not inferred from file pins or this local synthetic validation.

The current SEVEN service_verify existing selectors remain ALL-RO: catalog plus
verify/recording/extraction for each exact static subject, using arguments().
This patch does NOT relax launcher paths, mounts, UID maps or allow host mounts.
Mapped nonempty recording remains unavailable: per-subject RW spool, scratch,
worker-policy binds, preserved original config paths, and offline service mounts
are not installed here. The launcher only accepts /ear-c32/* targets and maps
host 110000 to UID 10001: do not copy/chown resources or rewrite configs to fit.
The v2 opaque catalog omits resource paths and fits the unchanged 8192-byte
helper bound; manifest loads validate that budget before accepting an extension.
Local queued execution is not target acceptance.
Empty/completed-only recording stays metadata-only. Enabled extraction is refused.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, cast

import mapped_extraction
import mapped_recording
import octopus_mapped_launcher as launcher
from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.models import load_json_object
from ear_api.module_manifests import discover_installed_modules
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile
from ear_api.runtime_projection import _v3
from existing_accounts import (
    CatalogBinding,
    ExistingAccounts,
    ExistingBinding,
    ResourcePin,
    SameStorageProof,
    _read,
    catalog_reply,
    encode_catalog,
)
from fair_slot import Readiness

if TYPE_CHECKING:
    from managed_runtime import ExistingAccountSource, ExistingRuntime, MappedWork


def _helper_exchange(argv: tuple[str, ...], data: bytes) -> dict:
    # Host only: do not drag provisioning/backend modules into the RO helper
    # rootfs. Only the explicit local recording action starts a stock worker.
    from octopus_mapped_backend import _helper_exchange as exchange

    return exchange(argv, data)


_ERROR = "existing runtime unavailable"
_ENTRYPOINT = "/opt/ear-c32/octopus_existing_runtime.py"
_API = Path("/ear-c32/api-config/api.json")
_MANIFEST = Path("/ear-c32/existing/bindings.json")
_DIRECTORY = Path("/ear-c32/directory/accounts.json")
_POLICY = Path("/ear-c32/policy")
_ACTIONS = ("catalog", "verify", "recording", "extraction")


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError(_ERROR)


def arguments(action: str, subject: str | None = None) -> tuple[str, ...]:
    _require(action in _ACTIONS and ((action == "catalog") == (subject is None)))
    return (
        "--mapped",
        "--config",
        str(_API),
        "--bindings",
        str(_MANIFEST),
        "--directory",
        str(_DIRECTORY),
        "--policy",
        str(_POLICY),
        action,
        *((subject,) if subject else ()),
    )


class Context:
    """Local protected config -> retained binding -> authoritative policy/lifecycle."""

    def __init__(
        self,
        config: Path,
        manifest: Path,
        directory: Path,
        policy: Path,
        *,
        mapped: bool = False,
        same_storage: Mapping[str, SameStorageProof] | None = None,
    ):
        _require(not mapped or same_storage is None)  # No local assertion as target evidence.
        self.mapped = mapped
        self.config, self.manifest = config, manifest
        self.raw = _read(config)
        settings = MultiuserSettings.model_validate(load_json_object(self.raw, authority=False))
        _require(settings.mode == "production")
        _require(settings.account_directory_file == directory)
        _require(settings.account_module_settings_directory == policy)
        self.store = ExistingAccounts(manifest, settings.accounts, same_storage=same_storage)
        self.directory = AccountDirectory(directory)
        self.policy = policy
        self.catalog = discover_installed_modules()
        self.bindings = self.store.load()

    def check(self, binding: ExistingBinding) -> None:
        _require(_read(self.config) == self.raw)
        _require(self.store.load()[binding.subject] == binding)

    def enabled(self, binding: ExistingBinding, module: str) -> bool | None:
        deployment = binding.module(module).enabled
        if deployment is False:
            return False  # Explicit protected deployment ceiling, not missing files.
        if module not in {"recording", "extraction"}:
            return deployment
        key = "recording_upload" if module == "recording" else "activity_notes"
        policy = AccountModuleControls(self.policy, binding.subject, self.catalog).snapshot()
        ceiling = policy.global_policy.modules.get(key)
        account = policy.account.modules.get(key) if policy.account is not None else None
        if (ceiling is not None and not ceiling.enabled) or (
            account is not None and not account.enabled
        ):
            return False
        if deployment is not True or account is None:
            return None  # Stock default-off is not evidence of explicit disable.
        return True

    def modules(self, binding: ExistingBinding) -> dict[str, dict[str, str]]:
        result = {}
        for name in ("storage", "recording", "gateway", "extraction"):
            enabled = self.enabled(binding, name)
            result[name] = {
                "binding": binding.module(name).state,
                "policy": "disabled"
                if enabled is False
                else ("enabled" if enabled is True else "unknown"),
            }
        return result

    @contextmanager
    def spool(self, binding: ExistingBinding, *, worker_locked: bool = False) -> Iterator[str]:
        """Classify metadata only. At the native gate the stock child owns worker.lock.

        Never construct RecordingIntake here: its worker startup recovers unknown
        jobs. A blocked/processing/committing/unrecognized state must stop before
        startup, not become idle or an automatic retry. Recheck at the native gate
        too; an interrupted recovery in the handoff gap is still unknown.
        """
        self.check(binding)
        _require(binding.module("recording").state == "bound")
        _require(binding.recording_cutoff is not None)
        _require({"spool_lock", "spool_blobs"} <= binding.resources.keys())
        pin = binding.resources["spool_lock"]
        pin.verify()
        with _directory(Path(pin.path).parent, trusted_parents=True) as parent:
            fd = os.open(
                Path(pin.path).name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent
            )
            try:
                info = os.fstat(fd)
                _require((info.st_dev, info.st_ino) == (pin.device, pin.inode))
                if not worker_locked:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                pin.verify()
                path = Path(binding.resources["spool_db"].path)
                # immutable=1 would ignore journals/locking: deliberately NOT used.
                for suffix in ("-wal", "-shm", "-journal"):
                    _require(not os.path.lexists(str(path) + suffix))
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
                ) as db:
                    try:
                        db.execute("PRAGMA query_only=ON")
                        db.execute("BEGIN")
                        _require(db.execute("PRAGMA user_version").fetchone() in {(2,), (3,)})
                        _require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
                        _require(
                            db.execute(
                                "SELECT skip_through FROM audio_cutover WHERE singleton=1"
                            ).fetchall()
                            == [(binding.recording_cutoff,)]
                        )
                        rows = db.execute(
                            "SELECT state,error FROM jobs WHERE seq>? AND kind='audio' "
                            "GROUP BY state,error",
                            (binding.recording_cutoff,),
                        ).fetchall()
                        _require(
                            all(
                                state in {"queued", "succeeded", "failed"}
                                and error not in {"commit_unknown", "interrupted"}
                                for state, error in rows
                            )
                        )
                        # Existing version-2 schema only; no initialization by stock.
                        db.execute(
                            "SELECT collection_channel_id,source,source_id,job_id "
                            "FROM source_bindings LIMIT 0"
                        )
                        self.check(binding)
                        yield "queued" if any(state == "queued" for state, _ in rows) else "idle"
                        self.check(binding)
                    finally:
                        db.rollback()
            finally:
                os.close(fd)

    def probe(self, binding: ExistingBinding) -> Readiness:
        try:
            self.check(binding)
            enabled = self.enabled(binding, "recording")
            if enabled is False:
                return Readiness.DISABLED
            if enabled is not True:
                return Readiness.UNKNOWN
            with self.spool(binding) as state:
                if state == "queued":
                    self.native(binding)  # Full exact config/resources, no writes or network.
                return Readiness.READY
        except Exception:
            return Readiness.UNKNOWN

    def native(self, binding: ExistingBinding):
        """Resolve ONLY the protected original config. No generated/fresh-lane paths."""
        self.check(binding)
        _require(not self.mapped)  # all-RO target selectors are deliberately unchanged.
        raw = _read(Path(binding.resources["recording_config"].path))
        _require(hashlib.sha256(raw).hexdigest() == binding.resources["recording_config"].sha256)
        value = load_json_object(raw, max_bytes=mapped_recording._MAX_CONFIG_BYTES, authority=False)
        frame = json.dumps(value, separators=(",", ":")).encode() + b"\n"
        _require(len(frame) <= mapped_recording._MAX_CONFIG_BYTES)
        settings = mapped_recording._settings_bytes(frame)
        _require(settings.spool_root == Path(binding.resources["spool"].path))
        _require(settings.storage_url == binding.role_storage_urls["native"])
        _require(settings.module_state_dir is not None)
        assert settings.module_state_dir is not None
        roots = (settings.scratch_dir, settings.module_state_dir)
        pins = []
        for path in roots:
            require_private_settings_root(path)
            info = path.stat()
            pins.append(
                ResourcePin(
                    path=str(path),
                    kind="directory",
                    device=info.st_dev,
                    inode=info.st_ino,
                    uid=info.st_uid,
                    gid=info.st_gid,
                    mode=info.st_mode & 0o777,
                )
            )
        reserved = [
            self.config.parent,
            self.manifest.parent,
            self.directory._file.path.parent,
            self.policy,
        ]
        files = []
        for other in self.store.load().values():
            for pin in other.resources.values():
                (reserved if pin.kind == "directory" else files).append(Path(pin.path))
            if other.subject != binding.subject and "recording_config" in other.resources:
                other_config = load_json_object(
                    _read(Path(other.resources["recording_config"].path)), authority=False
                )
                for key in ("scratch_dir", "module_state_dir"):
                    if key in other_config:
                        reserved.append(Path(other_config[key]))
        require_disjoint_settings(reserved, None, roots, ())
        require_disjoint_settings((), None, roots, files)
        executable = mapped_recording._executable(
            str(Path(sys.executable).with_name("ear-native-worker"))
        )
        self.check(binding)
        return frame, settings, tuple(pins), executable

    def recording(
        self,
        binding: ExistingBinding,
        permit: Callable[[], bool],
        stopping: Callable[[], bool] = lambda: False,
    ) -> str:
        self.check(binding)
        if stopping():
            return "stopped"
        enabled = self.enabled(binding, "recording")
        if enabled is False:
            return "disabled"
        _require(enabled is True)
        with self.spool(binding) as state:
            if state == "queued":
                self.native(binding)
        # The outer owner re-probes the selected lane. Do not hold the worker
        # lock here (or start stock, which holds it through its native gate).
        if permit() is not True or stopping():
            return "refused"
        with self.spool(binding) as state:
            if self.enabled(binding, "recording") is not True:
                return "refused"
            if state == "idle":
                with self.directory.runtime_admission(binding.subject) as allowed:
                    return "idle" if allowed and not stopping() else "refused"
            native = self.native(binding)
        frame, settings, pins, executable = native
        assert settings.module_state_dir is not None
        target = PrivateSettingsFile(
            settings.module_state_dir / "module-center-state.json",
            4096,
            _ERROR,
            trusted_parents=True,
        )

        def refresh() -> bool:
            _require(self.native(binding) == native)
            for pin in pins:
                pin.verify()
            with target.locked(write=True) as fd:
                policy = AccountModuleControls(
                    self.policy, binding.subject, self.catalog
                ).snapshot()
                target.write(fd, _v3(policy, self.catalog))
            return self.enabled(binding, "recording") is True and mapped_recording._enabled(
                settings
            )

        if stopping() or not refresh():
            return "refused"

        @contextmanager
        def grant() -> Iterator[bool]:
            # Stock has verified Storage identity and holds the original worker
            # lock. All checks/IO finish BEFORE the short lifecycle fence.
            if stopping() or not refresh():
                yield False
                return
            with self.spool(binding, worker_locked=True):
                pass
            with self.directory.runtime_admission(binding.subject) as allowed:
                # Reuse _worker: literal grant write AND flush happen here.
                yield allowed and not stopping()

        task = AccountModuleControls(self.policy, binding.subject, self.catalog).bind_for_task(
            "recording_upload"
        )()
        if task is None:
            return "disabled"
        try:
            frame = mapped_recording.bind_placement(
                frame,
                task.global_settings.values,
                (task.global_settings.revision, task.account_settings.revision),
            )
        except mapped_recording.ProcessingPaused:
            return "disabled"
        except mapped_recording.PlacementUnavailable:
            return "invalid_config"
        status = mapped_recording._worker(executable, frame, grant)
        # A claimed result can hide a lost offline execution. The outer runtime
        # already holds unknown/commit_unknown; never release it as mere claimed.
        # Busy after the handoff also implies an unaccounted original worker.
        return "unknown" if status in {"claimed", "worker_unavailable", "busy"} else status

    def extraction(self, binding: ExistingBinding) -> bool:
        self.check(binding)
        # No State(), no consumer polling and no Gateway request on this path.
        _require(self.enabled(binding, "extraction") is False)
        return False


def _posture(ctx: Context) -> None:
    _require(sys.platform == "linux")
    _require(os.getresuid() == (10001,) * 3 and os.getresgid() == (10001,) * 3)
    _require(not os.getgroups())
    launcher._check_maps()
    fields = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
        if ":" in line
    )
    _require(fields["NoNewPrivs"].strip() == "1")
    _require(
        all(int(fields[k], 16) == 0 for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh"))
    )
    paths = {ctx.config, ctx.manifest, ctx.directory._file.path.parent, ctx.policy}
    for binding in ctx.bindings.values():
        paths.update(Path(p.path) for p in binding.resources.values())
    _require(all(os.statvfs(p).f_flag & os.ST_RDONLY for p in paths))


class RemoteAccounts:
    """Catalog read in the attested mapped namespace, never host DAC bypass."""

    def __init__(self, path: Path, view):
        self.path, self.view = path, view
        self.previous: dict[str, CatalogBinding] = {}

    @property
    def subjects(self) -> frozenset[str]:
        return self.view.static_subjects

    def argv(self, action: str, subject: str | None = None) -> tuple[str, ...]:
        return launcher.build_argv(self.path, "service_verify", subject, ("existing", action))

    def load(self) -> dict[str, CatalogBinding]:
        self.view()
        reply = _helper_exchange(self.argv("catalog"), b"{}")
        encode_catalog(reply)
        _require(set(reply) == {"version", "api_sha256", "accounts"})
        _require(type(reply["version"]) is int and reply["version"] == 2)
        _require(reply["api_sha256"] == self.view.binding.api_config_sha256)
        _require(type(reply["accounts"]) is list and len(reply["accounts"]) == 2)
        entries = [CatalogBinding.model_validate(e) for e in reply["accounts"]]
        result = {b.subject: b for b in entries}
        _require(result.keys() == self.subjects)
        listeners = [listener for binding in result.values() for listener in binding.endpoints]
        _require(len(listeners) == len(set(listeners)))
        _require(all(result[s].extends(b) for s, b in self.previous.items()))
        self.view()
        self.previous = result
        return result

    def resolve(self, binding: CatalogBinding, check: Callable[[], None]) -> MappedWork:
        from managed_runtime import MappedWork

        def inspect():
            check()
            _require(self.load()[binding.subject] == binding)
            reply = _helper_exchange(self.argv("verify", binding.subject), b"{}")
            _require(set(reply) == {"readiness", "modules"})
            _require(set(reply["modules"]) == {"storage", "recording", "gateway", "extraction"})
            for module in reply["modules"].values():
                _require(set(module) == {"binding", "policy"})
                _require(module["binding"] in {"bound", "pending"})
                _require(module["policy"] in {"enabled", "disabled", "unknown"})
            readiness = Readiness(reply["readiness"])
            _require(readiness in {Readiness.READY, Readiness.DISABLED, Readiness.UNKNOWN})
            check()
            return readiness, reply["modules"]

        _, modules = inspect()

        def probe():
            try:
                return inspect()[0]
            except Exception:
                return Readiness.UNKNOWN

        tick = mapped_extraction.bind_tick(self.argv("extraction", binding.subject))
        return MappedWork(self.argv("recording", binding.subject), probe, tick, modules)


def assemble_existing(path: Path, view) -> ExistingRuntime:
    from managed_runtime import ExistingRuntime

    accounts = RemoteAccounts(path, view)
    # The unchanged host adapter uses only subject/endpoints/equality, never
    # resource paths. Keep its full-binding annotations local to this boundary;
    # do not reconstruct fake ResourcePins just to satisfy that nominal type.
    return ExistingRuntime(
        cast("ExistingAccountSource", accounts),
        cast("Callable[[ExistingBinding, Callable[[], None]], MappedWork]", accounts.resolve),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("config", "bindings", "directory", "policy"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--mapped", action="store_true")
    parser.add_argument("action", choices=_ACTIONS)
    parser.add_argument("subject", nargs="?")
    args = parser.parse_args(argv)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    stop = Event()
    try:
        with mapped_extraction.mvp_worker.stopping(stop):
            ctx = Context(
                args.config, args.bindings, args.directory, args.policy, mapped=args.mapped
            )
            if args.mapped:
                _require(
                    (args.config, args.bindings, args.directory, args.policy)
                    == (_API, _MANIFEST, _DIRECTORY, _POLICY)
                )
                _posture(ctx)
            _require((args.action == "catalog") == (args.subject is None))
            if args.action == "catalog":
                reply = catalog_reply(ctx.bindings, hashlib.sha256(ctx.raw).hexdigest())
                code = 0
            else:
                binding = ctx.bindings[args.subject]
                if args.action == "verify":
                    reply = {"readiness": ctx.probe(binding).value, "modules": ctx.modules(binding)}
                    code = 0
                elif args.action == "recording":
                    status = (
                        "stopped"
                        if stop.is_set()
                        else ctx.recording(
                            binding,
                            lambda: not stop.is_set() and mapped_extraction._permit(),
                            stop.is_set,
                        )
                    )
                    reply, code = {"status": status}, mapped_recording._OUTCOMES.get(status, 1)
                else:
                    ctx.extraction(binding)
                    reply, code = {"status": "not_admitted"}, 3
    except Exception:
        reply = {"status": "unknown" if args.action == "recording" else "unavailable"}
        code = 1
    finally:
        logging.disable(previous)
    print(json.dumps(reply, separators=(",", ":")), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
