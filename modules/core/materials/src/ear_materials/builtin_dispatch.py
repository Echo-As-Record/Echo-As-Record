"""Operator entry point for separately installed recording and GPS preprocessors."""

import argparse
import json
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(prog="ear-material-dispatch", description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Private materials inbox")
    parser.add_argument("--target", required=True, help="Pinned target name in route policy")
    parser.add_argument("--kind", choices=("recording_audio", "gps_points"), required=True)
    parser.add_argument("--recording-root", type=Path, help="Existing native recording intake")
    args = parser.parse_args()
    try:
        if args.kind == "recording_audio":
            if args.recording_root is None:
                parser.error("recording destination requires --recording-root")
            from ear_adapter.material_processing import dispatch as dispatch_recording

            state = dispatch_recording(args.root, args.target, args.recording_root)
        else:
            if args.recording_root is not None:
                parser.error("GPS destination does not use --recording-root")
            from geo_adapter.material_processing import dispatch as dispatch_gps
            from geo_adapter.material_processing import storage_settings

            try:
                url, token = storage_settings()
            except ValueError:
                parser.error("GPS requires a protected Storage origin and adapter token")
            state = dispatch_gps(args.root, args.target, url, token)
    except Exception:
        # Never print payload, exception body, endpoint, private paths or credentials.
        print("material_dispatch_unavailable", file=sys.stderr)
        return 1
    print(json.dumps({"state": state}))
    return 0 if state in {"dispatched", "idle"} else 1
