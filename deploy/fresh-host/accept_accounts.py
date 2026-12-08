#!/usr/bin/env python3
"""Opt-in HTTP acceptance for a disposable, enrolled, account-only fresh v2 site.

Never activates a provisioner, starts workers, retries writes, or reads Storage
credentials. Uses only the generation's owner-only systemd Web Unix socket.
A failed run can have created accounts: never adopt or reset them. The explicit
continuation mode accepts only a pinned, completed prior two-account fixture.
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
from contextlib import contextmanager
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


@contextmanager
def acceptance_locks(root):
    # The purge worker reads installed.json under a shared flock on this same
    # directory inode. An EX here starves that worker for the whole acceptance.
    d = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    name = ".accept-accounts.lock"
    try:
        state = os.fstat(d)
        need(
            state.st_uid == state.st_gid == UID
            and stat.S_IMODE(state.st_mode) == 0o700
            and os.path.samestat(state, root.lstat()),
            "untrusted state directory",
        )
        try:
            fcntl.flock(d, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("generation installation or maintenance is active") from None
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(name, flags, 0o600, dir_fd=d)
        try:

            def verify():
                current = os.fstat(fd)
                need(
                    stat.S_ISREG(current.st_mode)
                    and stat.S_IMODE(current.st_mode) == 0o600
                    and current.st_size == 0
                    and current.st_nlink == 1
                    and current.st_uid == current.st_gid == UID
                    and os.path.samestat(current, os.stat(name, dir_fd=d, follow_symlinks=False))
                    and os.path.samestat(state, root.lstat()),
                    "untrusted acceptance lock",
                )

            verify()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("another acceptance is active") from None
            verify()
            yield verify
            verify()
        finally:
            os.close(fd)  # Never unlink: all acceptance callers must see the same inode.
    finally:
        os.close(d)


def check_lanes(root, expected):
    lanes = root / "host/lanes"
    i = lanes.lstat()
    need(
        lanes.resolve(strict=True) == lanes
        and stat.S_ISDIR(i.st_mode)
        and i.st_uid == i.st_gid == UID
        and stat.S_IMODE(i.st_mode) == 0o700,
        "untrusted physical lane directory",
    )
    need({p.name for p in lanes.iterdir()} == set(expected), "unexpected physical lane set")
    if not expected:
        return {}
    slot = root / "host/slot"
    owner = private_json(root / "host/managed-runtime-owner.json")
    pin = slot.lstat()
    fp = owner.get("inventory")
    need(
        type(fp) is str
        and re.fullmatch("[a-f0-9]{64}", fp)
        and slot.resolve(strict=True) == slot
        and stat.S_ISDIR(pin.st_mode)
        and owner
        == dict(
            version=1, slot_directory=str(slot), device=pin.st_dev, inode=pin.st_ino, inventory=fp
        ),
        "wrong physical lane generation",
    )
    result = {}
    for subject in expected:
        plan = private_json(lanes / subject / "plan.json")
        # This disposable account-only profile provisions direct stock plans, not
        # standby slots, retained lanes, custom adapters or calibrated variants.
        ports = [plan.get(k) for k in ("storage_port", "gateway_port", "nats_port")]
        need(
            plan.keys()
            == {
                "version",
                "subject",
                "claim",
                "fingerprint",
                "binding_token",
                "pg_password",
                "nats_token",
                "storage_port",
                "gateway_port",
                "nats_port",
            }
            and type(plan["version"]) is int
            and plan["version"] == 1
            and plan["subject"] == subject
            and plan["fingerprint"] == fp
            and type(plan["claim"]) is str
            and re.fullmatch("[a-f0-9]{24}", plan["claim"])
            and all(type(v) is int and 1024 <= v <= 65535 for v in ports)
            and len(set(ports)) == 3
            and all(
                type(plan[k]) is str and re.fullmatch("[A-Za-z0-9_-]{43}", plan[k])
                for k in ("binding_token", "pg_password", "nats_token")
            ),
            "not the matching stock fixture plan",
        )
        result[subject] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).digest()
    return result  # In memory only. Never expose plan fields or hashes.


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


def check_accounts(
    request,
    owner,
    *,
    timeout,
    purge_new=False,
    after_fixture_run=None,
    clock=time.monotonic,
    pause=time.sleep,
):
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
        # Require the chosen capability before issuing any credential. Never probe by mutation.
        need(result.get("purge_enabled", False) is purge_new, "unexpected account purge capability")
        rows = result.get("accounts")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise Refused("invalid account list")
        return [dict(row) for row in rows]  # independent snapshots of public scalar fields

    need(
        after_fixture_run is None
        or (purge_new and re.fullmatch("[a-f0-9]{12}", after_fixture_run)),
        "prior fixture requires a pinned purge acceptance",
    )
    need(me(owner) == {"subject": "owner", "role": "admin"}, "wrong bootstrap identity")
    before = users()
    expected: dict[str, tuple[str, str, str | None]] = {"owner": ("admin", "active", None)}
    if after_fixture_run is not None:
        expected[f"accept-{after_fixture_run}-a"] = ("user", "removed", "completed")
        expected[f"accept-{after_fixture_run}-b"] = ("user", "active", None)
    need(
        len(before) == len(expected)
        and {
            r.get("subject"): (r.get("role"), r.get("state"), r.get("purge_state")) for r in before
        }
        == expected
        and all(type(r.get("revision")) is int and r["revision"] > 0 for r in before),
        "requires exactly the selected disposable fixture accounts",
    )
    # Snapshot independently of further response object mutation and compare every field.
    prior = {r["subject"]: r.copy() for r in before}
    run = secrets.token_hex(6)
    need(run != after_fixture_run, "fixture nonce collision")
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
        and len(after) == len(prior) + 2
        and {a["subject"] for a in after} == {*prior, *subjects}
        and all(a == prior[a["subject"]] for a in after if a["subject"] in prior),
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
    lifecycle = {}
    if purge_new:
        # Never accept a subject from CLI, inventory or existing rows as an erase target.
        target, peer = subjects
        start = clock()
        row = call(
            "confirm new fixture deletion",
            "POST",
            ACCOUNTS + "/" + target + "/purge",
            owner,
            202,
            {"confirm_subject": target, "expected_revision": revisions[target]},
        )
        need(
            row.get("subject") == target
            and row.get("state") == "removed"
            and row.get("purge_state") == "pending",
            "target deletion not accepted",
        )
        call("old credential revoked", "GET", "/v1/me", credentials[0], 401)
        while True:
            members = users()
            remaining_rows = [r for r in members if r["subject"] != target]
            need(
                remaining_rows == [r for r in after if r["subject"] != target],
                "peer account changed",
            )
            targets = [r for r in members if r["subject"] == target]
            need(
                len(targets) == 1 and targets[0].get("state") == "removed", "revoked target changed"
            )
            state = targets[0].get("purge_state")
            if state == "completed":
                break
            need(state != "failed", "deletion reported failed")
            need(state == "pending", "unexpected deletion state")
            remaining = start + timeout - clock()
            need(remaining > 0, "timed out waiting for deletion completion")
            pause(min(1, remaining))
        own = call(
            "peer read after deletion", "GET", "/v1/records/feedback/" + ids[1], credentials[1], 200
        )
        need(
            own.get("source", {}).get("device") == "api_" + peer and own.get("id") == ids[1],
            "peer data lost",
        )
        call("deleted credential still denied", "GET", "/v1/me", credentials[0], 401)
        need(users() == members, "account directory changed after deletion readback")
        lifecycle = {
            "fixture_run": run,
            "purge_completed": True,
            "purge_seconds": round(clock() - start, 3),
            "peer_record_preserved": True,
        }
    return {
        **lifecycle,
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


def require_lifecycle(site, binding, generation):
    """Pin the fixture to one proof family; never reinterpret a never-stored receipt."""
    profile = site.get("lifecycle_profile")
    need(
        isinstance(generation, str)
        and re.fullmatch("[0-9a-f]{64}", generation)
        and profile == binding.get("lifecycle_profile"),
        "wrong lifecycle generation",
    )
    if profile == "account-purge-v1":
        need(
            not {"device_exchange", "device_worker_image"}.intersection(site)
            and binding.get("device_never_generation") == generation
            and binding.get("device_purge_generation") is None,
            "wrong lifecycle generation",
        )
    else:
        need(
            profile == "account-purge-earlink-v1"
            and site.get("device_exchange") is True
            and binding.get("device_purge_generation") == generation
            and binding.get("device_never_generation") is None,
            "wrong lifecycle generation",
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
    parser.add_argument(
        "--purge-new-fixture-in-generation",
        metavar="GENESIS_SHA",
        help="pin a disposable lifecycle site by genesis ID; delete only a newly created fixture",
    )
    parser.add_argument(
        "--after-fixture-run",
        metavar="12HEX",
        help="pin one completed disposable fixture; never reuse its subjects",
    )
    parser.add_argument("--timeout", type=int, default=900)
    a = parser.parse_args(argv)
    try:
        root = a.state
        generation = a.purge_new_fixture_in_generation
        previous = a.after_fixture_run
        need(
            previous is None or (generation is not None and re.fullmatch("[a-f0-9]{12}", previous)),
            "prior fixture requires a pinned purge acceptance",
        )
        if generation is not None:
            need(re.fullmatch("[0-9a-f]{64}", generation), "invalid generation ID")
        need(
            os.geteuid() == os.getegid() == UID and 5 <= a.timeout <= 3600,
            "invalid identity or timeout",
        )
        need(
            root == root.resolve(strict=True)
            and root.parent == Path(pwd.getpwuid(UID).pw_dir)
            and (
                re.fullmatch("ear-accept(?:ance)?-[a-z0-9-]{1,32}", root.name)
                or generation is not None
            ),
            "requires a dedicated ear-accept-NAME or ear-acceptance-NAME state",
        )
        name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
        with acceptance_locks(root) as verify_lock:
            receipt = private_json(root / "installed.json")
            binding = private_json(root / "host/binding.json")
            need(
                receipt["site"]["root"] == str(root)
                and receipt["site"]["name"] == name
                and binding["version"] == 2
                and binding["installation_mode"] == "fresh"
                and [binding["api_container_id"], binding["api_image_id"]]
                == receipt["containers"]["api"],
                "wrong generation",
            )
            if generation is not None:
                require_lifecycle(receipt["site"], binding, generation)
            need(
                private_json(root / "host/account-service.json")
                == {"version": 1, "unit": name + "-accounts.service", "scope": "account-only"},
                "requires enrolled account-only installation",
            )
            old_lanes = [f"accept-{previous}-b"] if previous else []
            prior_plans = check_lanes(root, old_lanes)
            require_active(name + "-accounts.service", root.parent)
            ident = private_json(a.owner_file)
            need(ident.get("subject") == "owner", "invalid owner document")
            web = PrivateWeb(Path("/run") / (name + "-web.sock"))

            def pinned_request(*args):
                verify_lock()
                return web(*args)

            result = check_accounts(
                pinned_request,
                token(ident.get("credential")),
                timeout=a.timeout,
                purge_new=generation is not None,
                after_fixture_run=previous,
            )
            if previous:
                final = check_lanes(root, [*old_lanes, "accept-" + result["fixture_run"] + "-b"])
                need(
                    all(final[k] == v for k, v in prior_plans.items()), "prior fixture plan changed"
                )
            verify_lock()
            print(json.dumps(result))
        return 0
    except Refused as error:
        print("acceptance refused: " + str(error), file=sys.stderr)
    except Exception:
        # No raw exception, path, token, request/response body, or private record.
        print("acceptance failed: invalid protected input or unavailable site", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
