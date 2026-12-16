"""Maintainer-only recording release against a verified, read-only split host.

Run in the native builder on a reviewed source export. Never read a live data
root. The resulting policy files are release inputs for separate review, not
arguments to the installer. No host executable or device image is rebuilt.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

from build import (
    PYTHON,
    build_engine,
    detach_provider,
    finish_processor,
    install_packages,
    native_target,
)
from ear_native_pack import POLICY, _host, pack

GRANTS = "module-grants.json"
KEY = "recording_upload"


def compose_update(base: Path, release: Path) -> None:
    """Retain the site's release grants. Never introduce another execution principal."""
    if not (base / GRANTS).is_file():
        # This is a new recording runtime. Its recording-only grant requires review.
        return
    if not (release / GRANTS).is_file():
        raise ValueError("select a runtime for the existing recording grant")
    previous = json.loads((base / GRANTS).read_bytes())
    current = json.loads((release / GRANTS).read_bytes())
    old = previous["modules"][KEY]
    new = current["modules"][KEY]
    if previous["version"] != 2 or old | {"options": new["options"]} != new:
        raise ValueError("unexpected previous recording grant")
    before = old["options"]["sha256"]
    after = new["options"]["sha256"]
    activity = previous["modules"].get("activity")
    if activity is not None and before != after:
        options = activity["options"]
        if options != {"recording_profile": "local-" + before}:
            raise ValueError("review retained transcript versions before rotating again")
        options.update(recording_profile="local-" + after, previous_recording_sha256=before)
    previous["modules"][KEY] = new
    (release / GRANTS).write_text(json.dumps(previous, separators=(",", ":")) + "\n")


def build(base: Path, output: Path, runtime: str | None) -> None:
    base = base.resolve(strict=True)
    output = output.absolute()
    if output.resolve().is_relative_to(base) or os.path.lexists(output):
        raise ValueError("use a new output directory outside the release")
    if not (base / POLICY).is_file() or (
        base / "ARCHITECTURE"
    ).read_text().strip() != native_target(runtime):
        raise ValueError("expected a verified native split host of the same architecture")
    policy = json.loads((base / POLICY).read_bytes())
    if policy.get("version") != 1 or policy.get("id") != KEY or policy.get("host") != _host(base):
        raise ValueError("recording update base does not match the approved host")
    restricted = (base / "restricted.py").is_file()
    if (runtime == "npu" and not restricted) or (runtime == "cuda" and restricted):
        raise ValueError("incompatible recording runtime")
    if not runtime and (base / GRANTS).is_file():
        raise ValueError("select an explicit recording runtime")
    python = base / PYTHON
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".processor-") as name:
        work = Path(name).resolve()
        stage, release, target = work / "publish", work / "release", work / "processor"
        stage.mkdir()
        release.mkdir()
        for relative in ("ARCHITECTURE", "SOURCE_COMMIT", "restricted.py"):
            if (base / relative).is_file():
                shutil.copyfile(base / relative, release / relative)
        if restricted:
            # Only copy public interpreter and ABI files; never the device SDK or data.
            shutil.copytree(
                base / "python", release / "python", ignore=shutil.ignore_patterns("site-packages")
            )
            for lib in ("lib", "lib64", "usr/lib"):
                source = base / "rootfs" / lib
                if source.is_dir():
                    shutil.copytree(source, release / "rootfs" / lib)
        install_packages(python, work / "env", work / "site", recording_only=True)
        detach_provider(work / "site", target)
        if runtime:
            build_engine(python, release, runtime, restricted=restricted)
            compose_update(base, release)
        finish_processor(python, release, target, recording_runtime=runtime, restricted=restricted)
        with (stage / "recording.earpack").open("xb") as stream:
            pack(target, release, stream, identifier=KEY, media=bool(runtime and restricted))
        shutil.copyfile(release / POLICY, stage / POLICY)
        if runtime:
            shutil.copyfile(release / GRANTS, stage / GRANTS)
        stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--recording-runtime", choices=("cpu", "cuda", "npu"))
    args = parser.parse_args()
    build(args.base, args.output, args.recording_runtime)
