"""Offline guard for rolling back the Ear API without rolling back account state.

Before first publication, rehearse a directory-aware fallback artifact and pin
its independently resolved local image ID with `seal`. Run in the API's path
and UID namespace against the exact protected config at its permanent path.
The receipt stays beside that config; neither is replaced during rollback.
Treat `seal` as a pre-publication operation; do not reseal during recovery.

To roll back after publication, keep ingress closed, stop new work and drain
in-flight work under the release lock. Use `check` with the image ID observed
from the proposed fallback artifact. If it fails, keep ingress closed. If it
passes, separately verify the mounts and run the rehearsed fallback against
that same live config and state, then verify auth and health before reopening.
Never start the legacy static config or restore account, policy, spool, or slot
snapshots. The guard does not quiesce services, switch images, or prove image
compatibility; no receipt (or no rehearsed compatible fallback) means hold.
It validates current state, not its history: a trusted host must never restore
accounts.json in place, even if the authority root and marker are unchanged.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

from ear_api.account_directory import AccountDirectory
from ear_api.interaction_paths import require_disjoint_settings, require_private_settings_root
from ear_api.models import load_json_object
from ear_api.multiuser import MultiuserSettings
from migrate_accounts import MigrationError, _json, _new_file, _Parser, _protected

RECEIPT = "rollback-receipt.json"
_IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")


def _inode(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def rollback_gate(config: Path, image_id: str, *, seal: bool = False) -> None:
    """Seal/create once, or check read-only. Never write the authority directory."""
    if not _IMAGE_ID.fullmatch(image_id):
        raise MigrationError("a pinned local image ID is required")
    if not config.name or config.resolve(strict=True) != config:
        raise MigrationError("use the canonical published config path")
    require_private_settings_root(config.parent)
    config_file = _protected(config)
    receipt_file = _protected(config.with_name(RECEIPT))
    with config_file.locked(write=seal) as root:
        raw = config_file.read(root)
        if raw is None:
            raise MigrationError("protected directory-aware config is required")
        settings = MultiuserSettings.model_validate(load_json_object(raw, authority=False))
        authority = settings.account_directory_file
        if settings.mode != "production" or authority is None:
            raise MigrationError("static account configuration is not a rollback target")
        paths = [
            authority.parent,
            settings.account_module_settings_directory,
            settings.managed_runtime_directory,
            settings.managed_runtime_resources_directory,
            *(path.parent for path in (settings.account_model_profile_files or {}).values()),
            *(lane.module_center_directory for lane in settings.accounts),
            *(lane.recording_intake_root for lane in settings.accounts),
        ]
        _check_placement(config, settings, paths)
        directory = AccountDirectory(authority)
        with directory._file.locked(write=False) as state_root:
            directory._read(state_root)
            # AccountDirectory atomically replaces accounts.json on legitimate changes;
            # bind to its stable root and marker instead of pinning mutable contents.
            marker = os.stat(directory._marker.path.name, dir_fd=state_root, follow_symlinks=False)
            receipt = _json(
                {
                    "version": 1,
                    "config_sha256": hashlib.sha256(raw).hexdigest(),
                    "fallback_image_id": image_id,
                    "authority_root": _inode(os.fstat(state_root)),
                    "authority_marker": _inode(marker),
                }
            )
            if config_file.read(root) != raw:
                raise MigrationError("rollback configuration changed during validation")
            if seal:
                _new_file(root, RECEIPT, receipt)
                os.fsync(root)
            elif receipt_file.read(root) != receipt:
                raise MigrationError("no matching sealed rollback target; keep ingress closed")


def _check_placement(config: Path, settings: MultiuserSettings, paths: list[Path | None]) -> None:
    # Staged config and authority may have a common parent, but neither the
    # config nor the receipt can be placed inside a mutable runtime root.
    require_disjoint_settings(
        [path for path in paths if path is not None],
        settings.accounts[0].static_dir,
        [],
        [
            config,
            config.with_name(RECEIPT),
            *(
                path
                for lane in settings.accounts
                for path in (lane.model_settings_file, lane.module_settings_file)
                if path is not None
            ),
        ],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("seal", "check"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--fallback-image-id", required=True)
    args = parser.parse_args(argv)
    try:
        rollback_gate(args.config, args.fallback_image_id, seal=args.action == "seal")
    except MigrationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        print("rollback validation or receipt write failed; keep ingress closed", file=sys.stderr)
        return 1
    print('{"status":"sealed"}' if args.action == "seal" else '{"status":"rollback_config_valid"}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
