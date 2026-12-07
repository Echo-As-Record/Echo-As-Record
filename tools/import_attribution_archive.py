"""Explicit operator CLI for one frozen account. DSNs are NEVER read from .env.

Requires the original legacy worker config/state/journal; empty or guessed paths
cannot authorize transfer. No remote model calls, broker connection or API routes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import ExitStack

from ear_storage.attribution_archive import ArchiveRefused, import_frozen_archive

try:
    from .mvp_worker import State, load_config
except ImportError:
    from mvp_worker import State, load_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("check", "freeze", "apply"))
    parser.add_argument("--legacy-config", required=True)
    parser.add_argument("--confirm-fence-all-source-principals", action="store_true")
    parser.add_argument("--confirm-source")
    parser.add_argument("--confirm-target")
    parser.add_argument("--confirm-backup-verified", action="store_true")
    args = parser.parse_args(argv)
    if args.confirm_fence_all_source_principals != (args.action == "freeze"):
        parser.error("freeze requires explicit confirmation and other actions forbid it")
    old_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        config = load_config(args.legacy_config)
        if config.module != "attribution" or config.consumer != "attribution":
            raise ValueError("original legacy worker required")
        namespace = json.dumps(
            [config.journal_namespace, config.module, config.consumer, config.storage_url]
        )
        with ExitStack() as stack:
            state = State(config, existing_only=True)
            stack.callback(state.close)
            state.validate()
            result = import_frozen_archive(
                os.environ["EAR_ATTRIBUTION_ARCHIVE_SOURCE_DSN"],
                os.environ["EAR_ATTRIBUTION_ARCHIVE_TARGET_DSN"],
                retired_token=config.storage_token.get_secret_value(),
                journal_directory=state.path / "journal",
                journal_namespace=namespace,
                action=args.action,
                confirm_source=args.confirm_source,
                confirm_target=args.confirm_target,
                backup_verified=args.confirm_backup_verified,
            )
        print(json.dumps(result))
        return 0
    except ArchiveRefused as exc:
        print(
            f"archive refused: {exc}; no activation; preserve databases and journals",
            file=sys.stderr,
        )
        return 1
    except Exception:
        print(
            "archive refused or commit unconfirmed; preserve both databases and journals",
            file=sys.stderr,
        )
        return 1
    finally:
        logging.disable(old_logging)


if __name__ == "__main__":
    raise SystemExit(main())
