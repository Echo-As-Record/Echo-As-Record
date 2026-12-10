"""Offline C32 identity migration for the two-static-lane production shape.

Pass an owner-private copy of the old MultiuserSettings JSON and name the human
admin subject(s) explicitly. A dry run validates without writing; --stage also
creates a fresh, named 0700 directory under an existing private scratch parent.
The output is host-path-specific and still references the original data and
settings: do not start it as a rehearsal against live services. This neither
starts managed runtime nor deploys Ear. See migration_rollback.py for the
separate rollback gate, which never switches to static authentication. An
explicit per-account policy snapshot can seed C31 controls for the existing lanes.
If staging fails, do not use or rerun into the partial directory.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from typing import Any, NoReturn

from ear_api.account_directory import _MARKER, AccountDirectory, _digest, _Entry, _State
from ear_api.account_module_controls import STOCK_MODULES, AccountModuleControls
from ear_api.config import Settings
from ear_api.interaction_paths import (
    _directory,
    require_disjoint_settings,
    require_private_settings_root,
)
from ear_api.models import load_json_object
from ear_api.module_manifests import discover_installed_modules
from ear_api.multiuser import MultiuserSettings
from ear_api.private_settings import PrivateSettingsFile
from ear_contracts.module_policy import policy_enabled
from existing_accounts import ExistingAccounts

CONFIG = "multiuser.json"
IDENTITIES = "identities"
ACCOUNTS = "accounts.json"
POLICY = "module-policy"
_LIMIT = 65536  # Same bound as ear-api's config loader.


class MigrationError(ValueError):
    """Only fixed, credential-free error messages may cross the CLI boundary."""


def _json(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def _protected(path: Path) -> PrivateSettingsFile:
    return PrivateSettingsFile(path, _LIMIT, "migration_input_unavailable", trusted_parents=True)


def _new_file(root: int, name: str, data: bytes) -> None:
    # No replace/rename of a preexisting path, including a marker or symlink.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=root), "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _prepare(
    old: MultiuserSettings,
    source: Path,
    stage_dir: Path,
    admin_subjects: Sequence[str],
    parent: int,
    policy_source: Path | None,
) -> tuple[dict[str, str], _State, set[str]]:
    ordinary = [b for lane in old.accounts for b in lane.bindings if b.role == "user"]
    operators = [b for lane in old.accounts for b in lane.bindings if b.role == "admin"]
    if (
        old.mode != "production"
        or len(ordinary) != 2
        or len(operators) != 1
        or old.account_directory_file is not None
    ):
        raise MigrationError("expected two static production lanes and one operator")
    admins = set(admin_subjects)
    if not admins or len(admins) != len(admin_subjects) or admins - {b.subject for b in ordinary}:
        raise MigrationError(
            "name one or both ordinary subjects as administrators, without repeats"
        )

    humans = {}
    for binding in ordinary:
        assert binding.token is not None  # MultiuserSettings rejects missing tokens.
        humans[binding.subject] = binding.token.get_secret_value()
    # Use the C32 directory's actual digest, schema and invariants. Do not issue an
    # extra admin credential or try to alias the operator into the human directory.
    identity = _State(
        version=1,
        accounts=[
            _Entry(
                subject=subject,
                role="admin" if subject in admins else "user",
                state="active",
                revision=1,
                issued=[_digest(login)],
            )
            for subject, login in humans.items()
        ],
    )
    try:
        os.stat(stage_dir.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        raise MigrationError("stage directory must not exist")
    # Include the whole scratch footprint in the live-path topology check, even
    # against configured paths that are currently absent or bind-mount aliases.
    reserved = [
        path
        for lane in old.accounts
        for path in (lane.recording_intake_root, lane.module_center_directory)
        if path is not None
    ]
    if old.account_module_settings_directory is not None:
        reserved.append(old.account_module_settings_directory)
    reserved.extend(path.parent for path in (old.account_model_profile_files or {}).values())
    files = [
        path
        for lane in old.accounts
        for path in (lane.model_settings_file, lane.module_settings_file)
        if path is not None
    ]
    if policy_source is not None:
        if old.account_module_settings_directory is not None:
            raise MigrationError("existing module settings must not be replaced")
        files.append(policy_source)
    require_disjoint_settings(reserved, old.accounts[0].static_dir, [stage_dir], [source, *files])
    used = {
        secret.get_secret_value()
        for lane in old.accounts
        for secret in (
            *(s for b in lane.bindings for s in (b.token, b.storage_token)),
            lane.location_upload_storage_token,
        )
        if secret is not None
    }
    return humans, identity, used


def _read_policy(raw: bytes | None, subjects: set[str]) -> dict[str, tuple[str, ...]]:
    if raw is None:
        raise MigrationError("protected policy snapshot is required")
    data = load_json_object(raw, authority=False)
    enabled = data.get("enabled_by_subject")
    if (
        data.keys() != {"version", "enabled_by_subject"}
        or type(data["version"]) is not int
        or data["version"] != 1
        or not isinstance(enabled, dict)
        or enabled.keys() != subjects
    ):
        raise MigrationError("name every existing subject exactly once in the policy snapshot")
    for modules in enabled.values():
        if (
            not isinstance(modules, list)
            or len(modules) > len(STOCK_MODULES)
            or any(not isinstance(module, str) or module not in STOCK_MODULES for module in modules)
            or len(set(modules)) != len(modules)
        ):
            raise MigrationError("policy snapshot must use distinct built-in module names")
    return {subject: tuple(sorted(modules)) for subject, modules in enabled.items()}


def _require_legacy_admission(old: MultiuserSettings, policy: dict[str, tuple[str, ...]]) -> None:
    # These apps had no per-account disable switch in the static configuration.
    # Refuse a snapshot that accidentally hides them or shuts off an active intake/read path.
    for lane in old.accounts:
        subject = next(binding.subject for binding in lane.bindings if binding.role == "user")
        required = {"activity_notes", "sequential_records"}
        broker = lane.module_center_directory
        if lane.recording_intake_root is not None and (
            broker is None or policy_enabled(broker, "recording_upload")
        ):
            required.add("recording_upload")
        if lane.location_upload_storage_token is not None and (
            broker is None or policy_enabled(broker, "location_upload")
        ):
            required.add("location_upload")
        if not required.issubset(policy[subject]):
            raise MigrationError("module policy would disable an existing application or intake")


def _write_policy(
    stage_dir: Path, root: int, policy: dict[str, tuple[str, ...]], old: MultiuserSettings
) -> None:
    # Retired input cannot be newly enabled; carry only the already-authorized archive read.
    archived_chat = {
        b.subject
        for lane in old.accounts
        if lane.chat_evidence_read
        for b in lane.bindings
        if b.role == "user"
    }
    os.mkdir(POLICY, 0o700, dir_fd=root)
    path = stage_dir / POLICY
    with _directory(path, trusted_parents=True) as fd:
        _new_file(fd, "global.json", _json({"version": 1, "modules": {}}))
        for subject, modules in policy.items():
            _new_file(
                fd,
                f"account-{subject}.json",
                _json(
                    {
                        "version": 1,
                        "modules": {
                            module: {"enabled": True, "revision": 1}
                            for module in (
                                *modules,
                                *(("librechat",) if subject in archived_chat else ()),
                            )
                        },
                    }
                ),
            )
        os.fsync(fd)
    catalog = discover_installed_modules()
    for subject, modules in policy.items():
        if any(module not in catalog or catalog[module].external for module in modules):
            raise MigrationError("policy requires a missing built-in module")
        snapshot = AccountModuleControls(path, subject, catalog).snapshot()
        if {module for module in STOCK_MODULES if snapshot.enabled(module)} != set(modules):
            raise MigrationError("staged module policy differs from reviewed snapshot")


def _candidate(
    original: dict[str, Any],
    directory_file: Path,
    humans: dict[str, str],
    used: set[str],
    *,
    policy_directory: Path | None,
) -> bytes:
    candidate = deepcopy(original)
    candidate["account_directory_file"] = str(directory_file)
    if policy_directory is not None:
        candidate["account_module_settings_directory"] = str(policy_directory)
    changed = set()
    for lane in candidate["accounts"]:
        for binding in lane["bindings"]:
            if binding["role"] != "user":
                continue  # The protected operator binding is still used for C32 system aliases.
            subject = binding["subject"]
            for _ in range(4):
                token = secrets.token_urlsafe(32)
                if token not in used:
                    break
            else:
                raise MigrationError("could not allocate distinct internal placeholders")
            used.add(token)
            binding["token"] = token
            changed.add(subject)
    encoded = _json(candidate)
    decoded = load_json_object(encoded, authority=False)
    # Undo only the allowed deltas and compare the complete serialized JSON;
    # do not silently drop fields, fill defaults or normalize user data bindings.
    if "account_directory_file" in original:
        decoded["account_directory_file"] = original["account_directory_file"]
    else:
        del decoded["account_directory_file"]
    if policy_directory is not None:
        if "account_module_settings_directory" in original:
            decoded["account_module_settings_directory"] = original[
                "account_module_settings_directory"
            ]
        else:
            del decoded["account_module_settings_directory"]
    for lane in decoded["accounts"]:
        for binding in lane["bindings"]:
            if binding["role"] == "user":
                binding["token"] = humans[binding["subject"]]
    if changed != humans.keys() or _json(decoded) != _json(original):
        raise MigrationError("unexpected settings changes")
    # The only model constraint that needs new directories is the topology of
    # account_directory_file. _prepare checks the entire prospective footprint;
    # staging checks the actual full model again with the real directories.
    for lane in candidate["accounts"]:
        Settings.model_validate(lane)
    return encoded


def migrate(
    source: Path,
    stage_dir: Path,
    *,
    admin_subjects: Sequence[str],
    stage: bool = False,
    policy_source: Path | None = None,
    existing_bindings_source: Path | None = None,
) -> None:
    """Validate a protected static snapshot; optionally write a private candidate."""
    for path in (
        source,
        stage_dir,
        *((policy_source,) if policy_source is not None else ()),
        *((existing_bindings_source,) if existing_bindings_source is not None else ()),
    ):
        if not path.name or path.resolve() != path:
            raise MigrationError("use absolute canonical paths, not aliases")
        require_private_settings_root(path.parent)
    input_file = _protected(source)
    with ExitStack() as stack:
        source_root = stack.enter_context(input_file.locked(write=False))
        parent = stack.enter_context(_directory(stage_dir.parent, trusted_parents=True))
        raw = input_file.read(source_root)
        if raw is None:
            raise MigrationError("protected source settings are required")
        original = load_json_object(raw, authority=False)
        old = MultiuserSettings.model_validate(original)
        humans, identity, used = _prepare(
            old, source, stage_dir, admin_subjects, parent, policy_source
        )
        existing = None
        proof = None
        if existing_bindings_source is not None:
            existing = ExistingAccounts(existing_bindings_source, old.accounts)
            proof = existing.load()
            # Scratch staging may not live inside any retained resource, even
            # those (worker state/journal/config) absent from the old API schema.
            for binding in proof.values():
                for pin in binding.resources.values():
                    path = Path(pin.path)
                    require_disjoint_settings(
                        (),
                        None,
                        (stage_dir, path) if pin.kind == "directory" else (stage_dir,),
                        (path,) if pin.kind == "file" else (),
                    )
            require_disjoint_settings((), None, (stage_dir,), (existing_bindings_source,))
            # Ready means a verified initialized binding, not live service health.
            # Without proof keep the identity uninitialized; HTTP may not invent ready.
            identity = identity.model_copy(
                update={
                    "accounts": [
                        row.model_copy(update={"initialization": "ready"})
                        for row in identity.accounts
                    ]
                }
            )
        policy = None
        policy_proof: tuple[PrivateSettingsFile, int, bytes] | None = None
        if policy_source is not None:
            policy_file = _protected(policy_source)
            policy_root = stack.enter_context(policy_file.locked(write=False))
            policy_raw = policy_file.read(policy_root)
            if policy_raw is None:
                raise MigrationError("protected policy snapshot is required")
            policy = _read_policy(policy_raw, set(humans))
            _require_legacy_admission(old, policy)
            policy_proof = policy_file, policy_root, policy_raw
        identities = stage_dir / IDENTITIES
        directory_file = identities / ACCOUNTS
        encoded = _candidate(
            original,
            directory_file,
            humans,
            used,
            policy_directory=stage_dir / POLICY if policy is not None else None,
        )
        if not stage:
            return
        # Single-use claim. No other invocation can enter even an incomplete stage.
        os.mkdir(stage_dir.name, 0o700, dir_fd=parent)
        with _directory(stage_dir, trusted_parents=True) as root:
            os.mkdir(IDENTITIES, 0o700, dir_fd=root)
            if policy is not None:
                _write_policy(stage_dir, root, policy, old)
            MultiuserSettings.model_validate(load_json_object(encoded, authority=False))
            with _directory(identities, trusted_parents=True) as directory:
                _new_file(directory, ACCOUNTS + ".initialized", _MARKER)
                _new_file(directory, ACCOUNTS, (identity.model_dump_json() + "\n").encode("ascii"))
                os.fsync(directory)
            # Read through the real directory contract before making the config available.
            store = AccountDirectory(directory_file)
            with store._file.locked(write=False) as directory:
                if store._read(directory) != identity:
                    raise MigrationError("staged directory differs from the intended identities")
            for row in identity.accounts:
                if store.authenticate(humans[row.subject]) != row.public():
                    raise MigrationError("staged login does not match its intended identity")
            if policy_proof is not None:
                checked_file, checked_root, checked_raw = policy_proof
                if checked_file.read(checked_root) != checked_raw:
                    raise MigrationError("module policy snapshot changed during staging")
                assert policy is not None
                _require_legacy_admission(old, policy)
            if existing is not None and existing.load() != proof:
                raise MigrationError("existing bindings changed during staging")
            if input_file.read(source_root) != raw:
                raise MigrationError("source settings changed during staging")
            _new_file(root, CONFIG, encoded)
            os.fsync(root)
        os.fsync(parent)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "invalid arguments; see --help\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--legacy-config", type=Path, required=True, help="protected JSON snapshot")
    parser.add_argument("--stage-dir", type=Path, required=True, help="new directory under scratch")
    parser.add_argument("--admin-subject", action="append", required=True, help="repeat if needed")
    parser.add_argument("--module-policy", type=Path, help="explicit protected policy snapshot")
    parser.add_argument(
        "--existing-bindings", type=Path, help="verified protected existing resources"
    )
    parser.add_argument(
        "--stage", action="store_true", help="write the candidate (default: dry run)"
    )
    args = parser.parse_args(argv)
    try:
        migrate(
            args.legacy_config,
            args.stage_dir,
            admin_subjects=args.admin_subject,
            stage=args.stage,
            policy_source=args.module_policy,
            existing_bindings_source=args.existing_bindings,
        )
    except MigrationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        # Validation and OS errors can carry input, paths or other private values.
        print("migration validation or staging failed", file=sys.stderr)
        return 1
    print('{"status":"staged"}' if args.stage else '{"status":"plan_valid"}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
