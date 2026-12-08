"""Run fresh account-only reconciliation; stop on the first unconfirmed outcome."""

import json
import signal
import subprocess
import sys
from pathlib import Path
from threading import Event


def command(host):
    if host != host.resolve(strict=True) or host.name != "host":
        raise ValueError("invalid host state")
    return [
        sys.executable,
        "-E",
        "-s",
        "-B",
        str(Path(__file__).with_name("octopus_mapped_runtime.py")),
        "--mapped",
        "--installation-mode",
        "fresh",
        "--provision-only",
        "--once",
        "--config",
        str(host / "account-only.json"),
        "--assembly",
        str(host / "admitted-assembly.json"),
        "--binding",
        str(host / "binding.json"),
        "--slot-directory",
        str(host / "slot"),
    ]


def loop(argv, stop, *, execute=subprocess.run):
    while not stop.is_set():
        result = execute(argv, capture_output=True, text=True)
        try:
            report = json.loads(result.stdout)
        except ValueError:
            return 1
        if result.returncode:
            # Only a *pre-admission* generation flock contention has no
            # possible effect. All other/ambiguous failures still stop the loop.
            if result.returncode == 75 and report == {
                "status": "offline_lock_busy",
                "provisioning": {},
                "prerequisites": {},
                "extraction": {},
                "modules": {},
                "recording": None,
                "recording_lane": None,
            }:
                stop.wait(5)
                continue
            return 1
        if not isinstance(report, dict) or report.get("status") != "done":
            return 1
        stop.wait(5)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(2)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    raise SystemExit(loop(command(Path(sys.argv[1])), stop))
