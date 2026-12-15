"""Run only in a fresh networkless test container with the named split archive."""

import hashlib
import http.client
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from accept_restricted import RUNTIME, request, wait

ROOT = Path("/opt/ear-next")
BASE = Path("/var/lib/ear-next")
CMD = [ROOT / "python/bin/python3.12", "-IBS", ROOT / "restricted.py"]
PACKAGE = Path("/reader.earmod")
PORT = 18187
APP = "sequential_records"
CONTROLS = "/v1/settings/module-controls"


def cli(*args, reject=False, user=0):
    result = subprocess.run(
        [*CMD, "module", *args],
        user=user,
        group=user,
        extra_groups=(),
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode != 0) == reject, result.stderr
    return result.stdout


def fingerprint():
    value = hashlib.sha256()
    for path in sorted(ROOT.rglob("*")):
        value.update(str(path.relative_to(ROOT)).encode() + b"\0")
        value.update(str(path.lstat().st_mode).encode() + b"\0")
        if path.is_symlink():
            value.update(os.readlink(path).encode())
        elif path.is_file():
            with path.open("rb") as f:
                value.update(hashlib.file_digest(f, "sha256").digest())
    return value.digest()


def api(token, path, *, status=200, enable=False):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    headers = {"Authorization": "Bearer " + token, "Origin": f"http://127.0.0.1:{PORT}"}
    try:
        if enable:
            headers["Content-Type"] = "application/json"
            conn.request(
                "PUT", path, json.dumps({"enabled": True, "expected_revision": 1}), headers
            )
        else:
            conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        assert response.status == status, (path, response.status)
        return response.read()
    finally:
        conn.close()


def inspect_account(token, *, installed, visible):
    settings = request(PORT, CONTROLS, token)["modules"]
    assert any(row["id"] == APP for row in settings) == installed
    views = request(PORT, "/v1/web-views", token)["modules"]
    assert any(row["id"] == APP for row in views) == visible
    replies = [
        api(token, path, status=200 if visible else 404)
        for path in ("/v1/source-timeline", f"/v1/apps/{APP}/source-timeline")
    ]
    if visible:
        assert json.loads(replies[0]) == json.loads(replies[1])


@contextmanager
def running(users):
    child = subprocess.Popen(CMD)
    try:
        wait(child, lambda: request(PORT, "/health/live") is not None)
        owner = json.loads((BASE / "home/ear-portable/handoff/owner.json").read_bytes())[
            "credential"
        ]
        if not users:
            for name in ("alpha", "bravo", "charlie", "delta", "echo"):
                token = request(PORT, "/v1/settings/accounts", owner, {"subject": name})[
                    "credential"
                ]
                users[name] = token
                request(PORT, RUNTIME, token, {})
        for name, token in users.items():
            wait(child, lambda token=token: request(PORT, RUNTIME, token)["state"] == "ready")
            assert request(PORT, "/v1/me", token)["subject"] == name
        wait(
            child,
            lambda: (
                len(list((BASE / "home/ear-portable/data/personal/sockets").glob("*.sock")))
                == len(users)
            ),
        )
        yield
    finally:
        if child.poll() is None:
            child.terminate()
        assert child.wait(timeout=180) == 0


def main():
    if (
        os.getuid()
        or os.getenv("EAR_DISPOSABLE_CONTAINER") != "yes"
        or os.path.lexists(BASE)
        or not (ROOT / "official-apps.json").is_file()
        or not Path("/.dockerenv").is_file()
        or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}
    ):
        raise RuntimeError("requires fresh disposable test container")
    before = fingerprint()
    assert json.loads(cli("list")) == []
    cli("install", PACKAGE, user=10011, reject=True)
    cli("install", Path("/etc/hosts"), reject=True)
    cli("enable", "../bad", reject=True)
    users = {}
    with running(users):
        a, b = users["alpha"], users["bravo"]
        inspect_account(a, installed=False, visible=False)
        cli("install", PACKAGE, reject=True)
    cli("install", PACKAGE)
    cli("install", PACKAGE, reject=True)
    assert not json.loads(cli("info", APP))["enabled"]
    slot = BASE / "official" / (APP + ".disabled")
    info = slot.stat()
    assert (info.st_uid, info.st_gid, info.st_mode) == (0, 10011, 0o100440)
    slot.chmod(0o660)
    cli("enable", APP, reject=True)
    slot.chmod(0o440)
    slot.write_bytes(PACKAGE.read_bytes() + b"changed")
    cli("enable", APP, reject=True)
    assert subprocess.run(CMD, capture_output=True, timeout=90).returncode != 0
    slot.write_bytes(PACKAGE.read_bytes())
    with running(users):
        inspect_account(a, installed=True, visible=False)
    cli("enable", APP)
    with running(users):
        cli("uninstall", APP, reject=True)
        api(a, f"{CONTROLS}/{APP}", enable=True)
        inspect_account(a, installed=True, visible=True)
        inspect_account(b, installed=True, visible=False)
    cli("disable", APP)
    with running(users):
        inspect_account(a, installed=True, visible=False)
    cli("uninstall", APP)
    assert not tuple(slot.parent.iterdir())
    with running(users):
        inspect_account(a, installed=False, visible=False)
    cli("install", PACKAGE)
    cli("enable", APP)
    with running(users):
        inspect_account(a, installed=True, visible=True)
        inspect_account(b, installed=True, visible=False)
    assert fingerprint() == before
    print("restricted reader lifecycle, five accounts and immutable host verified")


if __name__ == "__main__":
    main()
