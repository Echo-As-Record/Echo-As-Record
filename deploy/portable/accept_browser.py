"""Browser-only acceptance for a NEW disposable portable instance, never a health check."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import selectors
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

DRIVER = (
    Path(__file__).resolve().parents[2]
    / "modules/core/storage/tests/managed_account_flow_browser.js"
)


def step(driver: subprocess.Popen, action: str, **fields) -> dict:
    assert driver.stdin and driver.stdout
    driver.stdin.write(json.dumps(dict(action=action, **fields)).encode() + b"\n")
    driver.stdin.flush()
    with selectors.DefaultSelector() as wait:
        wait.register(driver.stdout, selectors.EVENT_READ)
        if not wait.select(45):
            sys.exit("FAIL: timed out waiting for browser action " + action)
    line = driver.stdout.readline(4096)
    if not line.endswith(b"\n"):
        sys.exit("FAIL: browser did not finish action " + action)
    reply = json.loads(line)
    if reply.get("ok") is not True:
        raise ValueError("browser did not confirm: " + action)
    return reply


@contextmanager
def browser(chrome: Path, port: int):
    with tempfile.TemporaryDirectory(prefix="ear-browser-") as tmp:
        driver = subprocess.Popen(
            [
                "node",
                str(DRIVER),
                str(chrome.resolve(strict=True)),
                tmp + "/profile",
                f"http://127.0.0.1:{port}",
                "2000-01-01",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            # The driver only writes fixed stage labels to stderr; stdout carries secrets.
            stderr=None,
            start_new_session=True,
            env={"PATH": os.environ["PATH"], "HOME": tmp},
        )
        try:
            yield driver
        finally:
            assert driver.stdin and driver.stdout
            driver.stdin.close()
            try:
                driver.wait(timeout=12)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(driver.pid, signal.SIGKILL)
                driver.wait()
            driver.stdout.close()
        if driver.returncode != 0:
            sys.exit("FAIL: browser driver did not exit cleanly")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chrome", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--create-disposable-account", required=True, action="store_true")
    parser.add_argument("--expect", choices=("ready", "directory-only"), default="ready")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid port")
    # Operator passes the private handoff via stdin, not argv, environment, or a log.
    owner = json.loads(sys.stdin.buffer.read(4097))
    if owner["subject"] != "owner":
        raise ValueError("fresh owner handoff required")
    subject = "accept-" + secrets.token_hex(6)
    with browser(args.chrome, args.port) as driver:
        # The driver checks the exact visible account list before the first write.
        user = step(driver, "create", subject=subject, peers=["owner"], token=owner["credential"])
        if args.expect == "directory-only":
            step(driver, "directory_only", subject=subject, token=user["credential"])
            result = (
                "owner created ordinary account in WebUI; ordinary login confirmed; "
                "personal initialization explicitly unavailable (not ready)."
            )
        else:
            step(driver, "uninitialized", subject=subject, token=user["credential"])
            step(driver, "initialize_any")
            step(driver, "ready", subject=subject)
            result = "ordinary account initialized and reached ready in WebUI."
    print("PASS: " + result)


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        sys.exit(f"FAIL: browser harness filesystem or pipe error (errno={exc.errno})")
    except (ValueError, KeyError, TypeError):
        # Never dump driver replies, credentials, form input, or request bodies.
        sys.exit("FAIL: check fresh instance, handoff, Chromium and expected runtime capability.")
