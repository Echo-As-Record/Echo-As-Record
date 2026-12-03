"""Private HTTP acceptance for the existing two-account synthetic preview."""

import http.client
import json
import sys
import time
import uuid

HOST = "127.0.0.1"
PORT = 18286
MODULES = "/v1/user-modules"
MODULE = f"{MODULES}/daily_digest"
CLAIM = "/v1/module-worker/claim"
COMPLETE = "/v1/module-worker/complete"


class ProbeFailure(Exception):
    pass


def expect(ok, check):
    if not ok:
        raise ProbeFailure(check)


def request(method, path, token=None, body=None):
    # No proxy environment, redirects, cookie jar, or credential-bearing output.
    conn = http.client.HTTPConnection(HOST, PORT, timeout=5)
    headers = {"Origin": f"http://{HOST}:{PORT}"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        res = conn.getresponse()
        return res.status, json.loads(res.read(256 * 1024))
    finally:
        conn.close()


def status(method, path, token=None, body=None, code=200):
    actual, data = request(method, path, token, body)
    expect(actual == code, f"unexpected HTTP status ({method} {path.split('/jobs/')[0]})")
    return data


def bindings_from_stdin():
    original, active = json.load(sys.stdin)
    expect(original["accounts"] == active["accounts"], "account config changed")
    accounts = active["accounts"]
    expect(len(accounts) == 2, "expected two accounts")
    bindings = [account["bindings"][0] for account in accounts]
    expect(len({item["token"] for item in bindings}) == 2, "duplicate browser credential")
    return bindings, active.get("interaction_workers", [])


def readiness(accounts, enabled):
    expect(not status("GET", "/v1/session").get("user_modules"), "anonymous module flag exposed")
    for item in accounts:
        token = item["token"]
        status("GET", "/health/ready", token)
        me = status("GET", "/v1/me", token)
        expect(me.get("subject") == item["subject"] and me.get("role") == "user", "wrong identity")
        session = status("GET", "/v1/session", token)
        expect(bool(session.get("user_modules")) == enabled, "account module flag mismatch")
        expect(not session.get("recording_upload"), "recording unexpectedly enabled")
        if not enabled:
            status("GET", MODULES, token, code=404)


def worker_boundaries(accounts, workers):
    expect(
        len(workers) == 2
        and {worker["subject"] for worker in workers}
        == {account["subject"] for account in accounts}
        and {worker["module_id"] for worker in workers} == {"daily_digest"}
        and len({item["token"] for item in [*workers, *accounts]}) == 4,
        "aliased or misconfigured worker bindings",
    )
    for token in [None, *(item["token"] for item in accounts)]:
        for path in (CLAIM, COMPLETE):
            expect(
                status("POST", path, token, {}, code=401) == {"code": "unauthenticated"},
                "non-worker credential reached worker route",
            )
    for worker in workers:
        token = worker["token"]
        for path in ("/v1/session", "/v1/me", "/health/ready", MODULES):
            expect(
                status("GET", path, token, code=401) == {"code": "unauthenticated"},
                "worker credential reached a browser route",
            )
        status("GET", CLAIM, token, code=405)
        # Both probes are non-mutating. The API must reject a scope in the body
        # and deny a completion without a live, matching capability.
        status("POST", CLAIM, token, {"subject": worker["subject"]}, code=422)
        expect(
            status(
                "POST",
                COMPLETE,
                token,
                {"request_id": str(uuid.uuid4()), "claim_id": "0" * 64, "result": None},
                code=409,
            )
            == {"code": "claim_denied"},
            "completion without a valid claim was not denied",
        )


def isolated_jobs(accounts):
    expect(status("GET", MODULES, code=401) == {"code": "unauthenticated"}, "anonymous module list")
    request_id = str(uuid.uuid4())
    job = f"{MODULE}/jobs/{request_id}"
    pairs = [
        (item["token"], f"Synthetic {side} {request_id[:8]}", days)
        for item, side, days in zip(accounts, ("A", "B"), (2, 5), strict=True)
    ]
    originals = []
    try:
        for token, prefix, _ in pairs:
            listed = status("GET", MODULES, token)["items"]
            expect([item["module_id"] for item in listed] == ["daily_digest"], "wrong catalog")
            status("GET", f"{MODULES}/unprovisioned_preview", token, code=404)
            expect(status("GET", job, token, code=404) == {"code": "job_not_found"}, "job exists")
            original = status("GET", MODULE, token)["settings"]
            values = {"prefix": prefix}
            updated = status(
                "PUT",
                f"{MODULE}/settings",
                token,
                {
                    "expected_revision": original["revision"],
                    "values": values,
                },
            )
            originals.append((token, updated["revision"], original["values"]))
            expect(updated["values"] == values, "settings write mismatch")

        for index, (token, prefix, days) in enumerate(pairs):
            expect(
                status("GET", MODULE, token)["settings"]["values"] == {"prefix": prefix},
                "settings crossed accounts",
            )
            body = {"request_id": request_id, "payload": {"days": days}}
            expect(
                status("POST", f"{MODULE}/jobs", token, body)["request_id"] == request_id,
                "job response mismatch",
            )
            if index == 0:
                expect(
                    status("GET", job, pairs[1][0], code=404) == {"code": "job_not_found"},
                    "account B can read A's job before submitting its own",
                )

        for token, prefix, days in pairs:
            deadline = time.monotonic() + 20
            while True:
                result = status("GET", job, token)
                if result["state"] == "succeeded":
                    break
                expect(result["state"] in {"queued", "processing"}, "demo job blocked")
                expect(time.monotonic() < deadline, "demo worker timed out")
                time.sleep(0.25)
            expect(
                result
                == {
                    "request_id": request_id,
                    "state": "succeeded",
                    "result": {
                        "prefix": prefix,
                        "days": days,
                        "digest": f"{prefix}: synthetic digest for {days} day(s)",
                    },
                },
                "worker result does not match only this account's settings and input",
            )
            body = {"request_id": request_id, "payload": {"days": days}}
            expect(
                status("POST", f"{MODULE}/jobs", token, body) == result, "idempotent retry failed"
            )
            body["payload"]["days"] = 1
            expect(
                status("POST", f"{MODULE}/jobs", token, body, code=409)
                == {"code": "request_id_conflict"},
                "changed payload did not conflict locally",
            )
    finally:
        restored = True
        for token, revision, values in originals:
            try:
                status(
                    "PUT",
                    f"{MODULE}/settings",
                    token,
                    {"expected_revision": revision, "values": values},
                )
            except Exception:
                restored = False  # Never overwrite a concurrent update.
        expect(
            restored, "settings restore failed or settings changed concurrently; inspect privately"
        )


if __name__ == "__main__":
    try:
        action = sys.argv[1]
        expect(action in {"baseline", "jobs"}, "unknown preview probe action")
        accounts, workers = bindings_from_stdin()
        readiness(accounts, enabled=(action == "jobs"))
        if action == "jobs":
            worker_boundaries(accounts, workers)
            isolated_jobs(accounts)
        else:
            expect(not workers, "unexpected worker bindings in the baseline config")
            for path in (CLAIM, COMPLETE):
                status("POST", path, accounts[0]["token"], {}, code=404)
        print("Preview HTTP " + action + " checks passed")
    except ProbeFailure as exc:
        sys.exit(str(exc))  # Only operator-authored check labels, never HTTP response bodies.
    except Exception as exc:
        sys.exit(f"Preview HTTP check failed ({type(exc).__name__})")
