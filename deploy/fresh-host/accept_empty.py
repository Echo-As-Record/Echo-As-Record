"""Opt-in destructive-to-no-existing-state integration check on a disposable Debian host."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


def probe(site, docker, *, earlink_checkout=None):
    here = Path(__file__).resolve().parent
    state = Path(json.loads(site.read_text())["state"]).expanduser()
    if os.path.lexists(state):
        raise ValueError("acceptance starts only with an absent state directory")
    argv = [
        sys.executable,
        "-IB",
        str(here / "install.py"),
        "bootstrap",
        "--site",
        str(site),
        "--docker",
        docker,
    ]

    def once(*, initial=False):
        source = (
            ["--earlink-checkout", str(earlink_checkout)] if initial and earlink_checkout else []
        )
        p = subprocess.run([*argv, *source], capture_output=True, text=True)
        if p.returncode:
            raise ValueError("bootstrap failed: " + p.stderr.strip())
        return json.loads(p.stdout)

    def evidence():
        return {
            f: hashlib.sha256((state / f).read_bytes()).hexdigest()
            for f in (
                "installed.json",
                "host/assembly.json",
                "host/binding.json",
                "host/offline-execution/lock",
                "host/enrollment.tar",
                "mapped-release/rootfs.manifest.json",
            )
        }

    first = once(initial=True)
    previous = evidence()
    second = once()
    if first != second or previous != evidence():
        raise ValueError("bootstrap changed an existing installation")
    return {
        "stage": "replayed-private-install",
        "state": str(state),
        "container_and_lock_receipt_unchanged": True,
        "runtime_metadata_unchanged": True,
        "postgres": second["prepare-runtime"]["private_postgres"],
        "root_enrollment_applied": False,
        "personal_account_ready": False,
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--site", required=True, type=Path)
    p.add_argument("--docker", default="docker")
    p.add_argument(
        "--earlink-checkout", type=Path, help="authorized SDK checkout for first boot only"
    )
    args = p.parse_args()
    result = probe(args.site, args.docker, earlink_checkout=args.earlink_checkout)
    print(json.dumps(result, indent=2))
