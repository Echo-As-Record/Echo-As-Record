"""Opt-in real release upgrade: preserve both logins, then initialize only in Chromium."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import secrets
import socket
import subprocess
import tarfile
import tempfile
from pathlib import Path

import pytest

from deploy.portable.accept_browser import browser, step


def _extract(archive: Path, destination: Path) -> Path:
    destination.mkdir(mode=0o700)
    # data_filter deliberately clears directory modes. Restore the caller's
    # umask after creating a private release, even on group-sharing desktops.
    previous = os.umask(0o077)
    try:
        with tarfile.open(archive, "r:gz") as package:
            package.extractall(destination, filter="data")
    finally:
        os.umask(previous)
    command = destination / "ear-portable/ear"
    if command.resolve(strict=True) != command or not os.access(command, os.X_OK):
        pytest.fail("expected the release's own executable launcher")
    return command


def _stop(command, env, root, service):
    stopped = subprocess.run([command, "stop"], env=env, cwd=root, capture_output=True, timeout=55)
    if stopped.returncode or stopped.stdout.strip() != b"stopped" or service.wait(10) != 0:
        pytest.fail("release did not stop cleanly")


def test_directory_only_upgrade_retains_web_logins_and_initializes():
    legacy = os.environ.get("EAR_PORTABLE_LEGACY_ARCHIVE")
    if not legacy:
        pytest.skip("supply a trusted directory-only native release for upgrade acceptance")
    current = os.environ.get("EAR_PORTABLE_NATIVE_ARCHIVE")
    chromium = os.environ.get("EAR_PORTABLE_CHROME")
    if not current or not chromium:
        pytest.fail("upgrade requires a real new native archive and Chromium")
    if Path(legacy).samefile(current):
        pytest.fail("upgrade requires two different releases")
    chrome = Path(chromium)
    # Shared process helper checks anonymous liveness and owns exactly its Popen child.
    production_process = runpy.run_path(
        str(Path(__file__).with_name("test_portable_native_release.py"))
    )["production_process"]
    # Keep Unix socket paths short regardless of pytest's generated test directory name.
    with tempfile.TemporaryDirectory(prefix="ear-up-", dir="/var/tmp") as temp:
        root = Path(temp)
        old = _extract(Path(legacy), root / "old")
        new = _extract(Path(current), root / "new")
        env = {
            "HOME": str(root / "home"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"),
            "XDG_STATE_HOME": str(root / "state"),
            "PATH": "",
        }
        handoff = root / "state/ear-portable/handoff/owner.json"
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        subject = "upgrade-" + secrets.token_hex(6)
        # Never put credentials in pytest comparisons, command arguments or diagnostics.
        stage = "legacy start"
        try:
            with production_process(old, env, port, root) as service:
                stage = "legacy owner handoff"
                digest = hashlib.sha256(handoff.read_bytes()).digest()
                owner = json.loads(handoff.read_bytes())["credential"]
                with browser(chrome, port) as session:
                    stage = "legacy owner login and ordinary account creation"
                    token = step(session, "create", subject=subject, peers=["owner"], token=owner)[
                        "credential"
                    ]
                    stage = "legacy ordinary login and unavailable personal environment"
                    step(session, "directory_only", subject=subject, token=token)
                stage = "legacy stop"
                _stop(old, env, root, service)
            stage = "upgrade start"
            with production_process(new, env, port, root) as service:
                stage = "upgrade handoff preservation"
                if hashlib.sha256(handoff.read_bytes()).digest() != digest:
                    pytest.fail("upgrade replaced the original owner handoff")
                stage = "upgrade login with original owner credential"
                with browser(chrome, port) as session:
                    step(session, "uninitialized", subject="owner", token=owner)
                stage = "upgrade login with original ordinary credential"
                with browser(chrome, port) as session:
                    step(session, "uninitialized", subject=subject, token=token)
                    stage = "ordinary WebUI initialization"
                    step(session, "initialize_any")
                    step(session, "ready", subject=subject)
                stage = "upgrade stop"
                _stop(new, env, root, service)
        except (Exception, SystemExit):
            pytest.fail(f"native upgrade failed at {stage}", pytrace=False)
