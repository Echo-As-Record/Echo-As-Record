#!/usr/bin/env python3
"""Explicit single-channel submission of already normalized RawRecord NDJSON."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ear_api.module_settings import ModuleSettingsStore
from ear_api.upstream import GatewayError

from tools.channel_evidence import (
    ChannelConfig,
    ChannelError,
    manifest,
    module_setting_declarations,
    run_file,
)
from tools.channel_evidence.config import PREFIX


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("manifest", help="show independent module settings (no secrets)")
    register = commands.add_parser(
        "register-settings", help="register the three channel namespaces"
    )
    register.add_argument("--settings-file", type=Path, required=True)
    submit = commands.add_parser("submit", help="POST explicitly selected normalized records")
    submit.add_argument("channel", choices=tuple(PREFIX))
    submit.add_argument(
        "--from-file", type=Path, required=True, help="RawRecord/NewRawRecord NDJSON"
    )
    submit.add_argument("--settings-file", type=Path, help="use the private central settings store")
    args = parser.parse_args(argv)
    if args.command == "manifest":
        print(json.dumps(manifest(), indent=2))
        return 0
    try:
        if args.command == "register-settings":
            store = ModuleSettingsStore(args.settings_file)
            for channel in PREFIX:
                store.bind(channel).register(module_setting_declarations(channel))
            print(json.dumps({"registered": list(PREFIX)}))
            return 0
        binding = None
        applied_revision = None
        if args.settings_file is None:
            config = ChannelConfig.from_env(args.channel, os.environ)
        else:
            binding = ModuleSettingsStore(args.settings_file).bind(args.channel)
            snapshot = binding.register(module_setting_declarations(args.channel))
            if snapshot["stored"]["enabled"] is False:
                binding.acknowledge(snapshot["revision"], restarted=True)
                print(json.dumps({"channel": args.channel, "status": "disabled"}))
                return 0
            config = ChannelConfig.from_settings(args.channel, snapshot["stored"], os.environ)
            applied_revision = snapshot["revision"]
        report = run_file(config, args.from_file)
        if binding is not None and applied_revision is not None:
            # Mark the precise saved configuration applied only after a successful pass.
            binding.acknowledge(applied_revision, restarted=True)
    except (ChannelError, GatewayError, OSError, ValueError) as exc:
        message = (
            str(exc) if isinstance(exc, ChannelError) else "channel setup or submission failed"
        )
        print(
            json.dumps({"channel": getattr(args, "channel", None), "error": message}),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"channel": args.channel, **asdict(report)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
