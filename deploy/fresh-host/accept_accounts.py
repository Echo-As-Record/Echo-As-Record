#!/usr/bin/env python3
"""Opt-in HTTP acceptance for a disposable, enrolled, account-only fresh v2 site.

Never activates a provisioner, starts workers, retries writes, or reads Storage
credentials. Uses only the generation's owner-only systemd Web Unix socket.
A failed run can have created accounts: preserve the site; never adopt or reset.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

ACCOUNTS = "/v1/settings/accounts"
RUNTIME = "/v1/settings/account-runtime"
ORIGIN = "http://127.0.0.1:18186"
LIMIT = 65536
UID = 1000


class Refused(Exception):
    """Only fixed, non-secret diagnostic strings may be raised here."""


def need(ok, reason):
    if not ok:
        raise Refused(reason)


def private_json(path):
    need(path.is_absolute() and path.resolve(strict=True) == path, "untrusted private path")
    directory = path.parent.stat()
    need(
        directory.st_uid == UID and stat.S_IMODE(directory.st_mode) == 0o700,
        "untrusted private directory",
    )
    for ancestor in path.parent.parents:
        info = ancestor.stat()
        need(info.st_uid in (0, UID) and not info.st_mode & 0o022, "untrusted path ancestor")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as f:
        i = os.fstat(fd)
        need(
            stat.S_ISREG(i.st_mode)
            and i.st_uid == UID
            and i.st_nlink == 1
            and stat.S_IMODE(i.st_mode) == 0o600
            and 0 < i.st_size <= LIMIT,
            "untrusted private document",
        )
        raw = f.read(LIMIT + 1)
        need(
            len(raw) == i.st_size and os.path.samestat(i, path.lstat()), "private document changed"
        )
        return json.loads(raw)


def token(value):
    need(
        type(value) is str and re.fullmatch(r"[A-Za-z0-9_-]{43}", value),
        "invalid account credential",
    )
    return value


def pin_socket(path):
    i = path.lstat()
    need(
        stat.S_ISSOCK(i.st_mode)
        and (i.st_uid, i.st_gid, stat.S_IMODE(i.st_mode), i.st_nlink) == (UID, UID, 0o600, 1),
        "untrusted Web socket",
    )
    return i.st_dev, i.st_ino, i.st_ctime_ns


def systemd_peer(s):
    return struct.unpack(
        "3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    ) == (1, 0, 0)


class PrivateWeb:
    def __init__(self, path):
        self.path = path
        self.pin = pin_socket(path)

    def __call__(self, method, route, credential, data=None):
        # No proxy, DNS fallback, redirects, cookie store, logging or credentials
        # in argv/env. Verify systemd's exact local listener BEFORE HTTP bytes.
        need(pin_socket(self.path) == self.pin, "Web socket changed")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(15)
            s.connect(str(self.path))
            need(
                systemd_peer(s) and pin_socket(self.path) == self.pin,
                "Web socket is not the pinned system listener",
            )
            h = http.client.HTTPConnection("127.0.0.1", 18186, timeout=15)
            h.auto_open = 0  # Never reconnect through HTTPConnection's default TCP route.
            h.sock = s
            try:
                headers = {
                    "Authorization": "Bearer " + token(credential),
                    "Origin": ORIGIN,
                    "Accept": "application/json",
                }
                if data is not None:
                    headers["Content-Type"] = "application/json"
                h.request(
                    method, route, None if data is None else json.dumps(data).encode(), headers
                )
                r = h.getresponse()
                need(
                    r.getheader("Content-Type", "").split(";")[0] == "application/json",
                    "unexpected response type",
                )
                raw = r.read(LIMIT + 1)
                need(len(raw) <= LIMIT, "response limit exceeded")
                return r.status, json.loads(raw)
            finally:
                h.close()


def id7():
    # Core contract uses UUIDv7; implementation also works on stock Python 3.11.
    n = (
        (time.time_ns() // 1_000_000) << 80
        | 7 << 76
        | secrets.randbits(12) << 64
        | 2 << 62
        | secrets.randbits(62)
    )
    return str(uuid.UUID(int=n))


def check_accounts(request, owner, *, timeout, clock=time.monotonic, pause=time.sleep):
    def call(step, method, path, key, expected, body=None):
        try:
            status, obj = request(method, path, key, body)
        except Exception:
            raise Refused(step + ": transport or JSON failure") from None
        need(status == expected and type(obj) is dict, step + ": unexpected HTTP response")
        return obj

    def me(key):
        return call("identity", "GET", "/v1/me", key, 200)

    def users() -> list[dict]:
        result = call("account list", "GET", ACCOUNTS, owner, 200)
        # This v2 generation has no purge consumer. Refuse BEFORE creating a test user,
        # rather than trying a destructive route to find out whether it is enabled.
        need(result.get("purge_enabled", False) is False, "unexpected account purge capability")
        rows = result.get("accounts")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise Refused("invalid account list")
        return rows

    need(me(owner) == {"subject": "owner", "role": "admin"}, "wrong bootstrap identity")
    before = users()
    need(
        type(before) is list
        and len(before) == 1
        and before[0].get("subject") == "owner"
        and before[0].get("state") == "active"
        and before[0].get("role") == "admin",
        "requires owner-only disposable installation",
    )
    run = secrets.token_hex(6)
    subjects = [f"accept-{run}-{c}" for c in "ab"]
    credentials = []
    for subject in subjects:
        issued = call(
            "create regular account",
            "POST",
            ACCOUNTS,
            owner,
            201,
            {"subject": subject, "role": "user"},
        )
        account = issued.get("account", {})
        need(
            account.get("subject") == subject
            and account.get("role") == "user"
            and account.get("state") == "active",
            "unexpected created account",
        )
        key = token(issued.get("credential"))
        need(
            key != owner
            and key not in credentials
            and me(key) == {"subject": subject, "role": "user"},
            "issued identity mismatch",
        )
        credentials.append(key)
        need(
            call("initial state", "GET", RUNTIME, key, 200) == {"state": "uninitialized"},
            "new account already initialized",
        )
        need(
            call("request initialization", "POST", RUNTIME, key, 202, {}) == {"state": "pending"},
            "initialization not pending",
        )
    deadline = clock() + timeout
    pending = set(range(2))
    while pending:
        for i in list(pending):
            state = call("read initialization", "GET", RUNTIME, credentials[i], 200).get("state")
            need(state in {"pending", "ready"}, "initialization blocked or lost")
            if state == "ready":
                pending.remove(i)
        if pending:
            remaining = deadline - clock()
            need(remaining > 0, "timed out waiting for account readiness")
            pause(min(2, remaining))

    # Same request ID, distinct marker. Neither request asks to run a model or
    # enables a rule. A 202 is not enough: read back the stored business record.
    rid = id7()
    ids = []
    for subject, key in zip(subjects, credentials, strict=True):
        rule = {"scope": "fresh acceptance", "instruction": subject, "enabled": False}
        answer = call(
            "write feedback",
            "POST",
            "/v1/feedback",
            key,
            202,
            {
                "request_id": rid,
                "module": "extraction",
                "command": {"kind": "rule_create", "rule": rule},
            },
        )
        fid = answer.get("feedback_id")
        need(
            type(fid) is str
            and re.fullmatch(
                r"[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", fid
            )
            and answer.get("root_feedback_id") == fid
            and answer.get("business_status") == "pending"
            and fid not in ids,
            "feedback acceptance mismatch",
        )
        ids.append(fid)

    after = users()
    need(
        type(after) is list
        and len(after) == 3
        and {a["subject"] for a in after} == {"owner", *subjects},
        "unexpected account set",
    )
    revisions = {a["subject"]: a["revision"] for a in after}
    for i, (subject, key) in enumerate(zip(subjects, credentials, strict=True)):
        other = 1 - i
        read_path = "/v1/records/feedback/"
        own = call("read own feedback", "GET", read_path + ids[i], key, 200)
        cmd = own.get("payload", {}).get("command", {})
        rule = cmd.get("rule", {})
        need(
            own.get("id") == ids[i]
            and own.get("data_type") == "feedback"
            and own.get("source", {}).get("device") == "api_" + subject
            and cmd.get("kind") == "rule_create"
            and rule.get("instruction") == subject
            and rule.get("enabled") is False,
            "stored feedback does not match writer and marker",
        )
        need(
            call("foreign feedback", "GET", read_path + ids[other], key, 404)
            == {"code": "not_found"},
            "foreign feedback was visible",
        )
        # Request the target's already-current role (no elevation or disable).
        # A 409 revision failure is not authorization denial.
        need(
            call(
                "foreign account write",
                "PUT",
                ACCOUNTS + "/" + subjects[other] + "/role",
                key,
                403,
                {"role": "user", "expected_revision": revisions[subjects[other]]},
            )
            == {"code": "admin_required"},
            "foreign administration not denied",
        )
    need(users() == after, "denied write changed account directory")
    return {
        "stage": "two-account-acceptance",
        "ready_accounts": 2,
        "own_feedback_readbacks": 2,
        "foreign_feedback_not_found": 2,
        "foreign_account_writes_forbidden": 2,
        "processing_requested": False,
    }


def require_active(unit, home):
    result = subprocess.run(
        [
            "/usr/bin/systemctl",
            "--user",
            "show",
            "--property=ActiveState,DropInPaths,FragmentPath",
            unit,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=10,
        check=False,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "XDG_RUNTIME_DIR": f"/run/user/{UID}"},
    )
    need(
        result.returncode == 0
        and dict(line.split("=", 1) for line in result.stdout.decode().splitlines())
        == {
            "ActiveState": "active",
            "DropInPaths": "",
            "FragmentPath": str(home / ".config/systemd/user" / unit),
        },
        "registered account-only provisioner is not active",
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument(
        "--owner-file",
        type=Path,
        required=True,
        help="operator-private copy of bootstrap owner JSON, never a bearer on the command line",
    )
    parser.add_argument("--create-two-test-accounts", action="store_true", required=True)
    parser.add_argument("--timeout", type=int, default=900)
    a = parser.parse_args(argv)
    try:
        root = a.state
        need(
            os.geteuid() == os.getegid() == UID and 5 <= a.timeout <= 3600,
            "invalid identity or timeout",
        )
        need(
            root == root.resolve(strict=True)
            and root.parent == Path(pwd.getpwuid(UID).pw_dir)
            and re.fullmatch("ear-accept(?:ance)?-[a-z0-9-]{1,32}", root.name),
            "requires a dedicated ear-accept-NAME or ear-acceptance-NAME state",
        )
        name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            fcntl.flock(
                fd, fcntl.LOCK_EX | fcntl.LOCK_NB
            )  # serialize installer/acceptance, not provisioner
            receipt = private_json(root / "installed.json")
            binding = private_json(root / "host/binding.json")
            need(
                receipt["site"]["root"] == str(root)
                and receipt["site"]["name"] == name
                and binding["version"] == 2
                and binding["installation_mode"] == "fresh"
                and binding["api_container_id"] == receipt["containers"]["api"][0],
                "wrong generation",
            )
            need(
                private_json(root / "host/account-service.json")
                == {"version": 1, "unit": name + "-accounts.service", "scope": "account-only"}
                and not any((root / "host/lanes").iterdir()),
                "requires enrolled unoccupied account-only installation",
            )
            require_active(name + "-accounts.service", root.parent)
            ident = private_json(a.owner_file)
            need(ident.get("subject") == "owner", "invalid owner document")
            web = PrivateWeb(Path("/run") / (name + "-web.sock"))
            result = check_accounts(web, token(ident.get("credential")), timeout=a.timeout)
            print(json.dumps(result))
        finally:
            os.close(fd)
        return 0
    except Refused as error:
        print("acceptance refused: " + str(error), file=sys.stderr)
    except Exception:
        # No raw exception, path, token, request/response body, or private record.
        print("acceptance failed: invalid protected input or unavailable site", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
