"""Disposable release checks; account creation + initialization are WebUI-only."""

from __future__ import annotations

import json
import runpy
import secrets
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from ear_contracts import new_id


@dataclass(frozen=True)
class Personal:
    subject: str
    credential: str = field(repr=False)
    record: str = field(repr=False)

    @property
    def headers(self):
        return {"Authorization": "Bearer " + self.credential}


def verify(port, users):
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=8, trust_env=False) as http:
        for caller in users:
            for owner in users:
                path = f"/v1/feedback/{owner.record}/status"
                result = http.get(path, headers=caller.headers)
                if caller == owner:
                    if result.status_code != 200 or result.json().get("status") != "pending":
                        raise ValueError(f"own feedback read failed: {result.status_code}")
                elif result.status_code != 404:
                    raise ValueError("crossed feedback ID not rejected")


def exercise(chrome, port, owner_file, *, with_stock_switch=True):
    driver = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "deploy/portable/accept_browser.py")
    )
    step = driver["step"]
    owner = json.loads(owner_file.read_bytes())["credential"]
    users = []
    origin = f"http://127.0.0.1:{port}"
    for _ in range(2):
        subject = "accept-" + secrets.token_hex(6)
        with driver["browser"](Path(chrome), int(port)) as session:
            token = step(
                session,
                "create",
                subject=subject,
                peers=["owner", *[u.subject for u in users]],
                token=owner,
            )["credential"]
            step(session, "uninitialized", subject=subject, token=token)
            step(session, "initialize_any")
            step(session, "ready", subject=subject)
            if with_stock_switch:
                step(session, "personal_module")
        # Independent authenticated data-plane test, not a provisioning API.
        # No provider/worker execution: we check durable acceptance, not completion.
        with httpx.Client(base_url=origin, timeout=8, trust_env=False) as http:
            headers = {"Authorization": "Bearer " + token, "Origin": origin}
            document = {
                "request_id": new_id(),
                "module": "extraction",
                "command": {
                    "kind": "rule_create",
                    "rule": {"scope": subject, "instruction": "Synthetic isolation check"},
                },
            }
            reply = http.post("/v1/feedback", headers=headers, json=document)
            if reply.status_code != 202:
                raise ValueError(f"private feedback failed: {reply.status_code}")
            record = reply.json()["feedback_id"]
            replay = http.post("/v1/feedback", headers=headers, json=document)
            if replay.status_code != 202 or replay.json()["feedback_id"] != record:
                raise ValueError("private replay mismatch")
            users.append(Personal(subject, token, record))
    verify(port, users)
    print("PASS: two WebUI initializations, feedback replay and crossed IDs")
    return users


def login_ready(chrome, port, user):
    driver = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "deploy/portable/accept_browser.py")
    )
    with driver["browser"](Path(chrome), int(port)) as session:
        driver["step"](session, "login_ready", subject=user.subject, token=user.credential)


SITE = "https://ear.example.test"


def verify_ingress(port, user, *, enabled):
    """Simulate the proxy's HTTP hop; never resolve a DNS name or send a token off-host."""
    local = f"http://127.0.0.1:{port}"
    host = SITE.removeprefix("https://")
    site = {"Host": host, "Origin": SITE}
    forged = {
        "X-Forwarded-Host": host,
        "X-Forwarded-Proto": "https",
        "Forwarded": f"host={host};proto=https",
    }
    with httpx.Client(base_url=local, timeout=8, trust_env=False) as http:

        def check(path, headers, expected, *, write=False):
            result = http.request("POST" if write else "GET", path, headers=headers)
            if result.status_code != expected:
                raise ValueError(f"unexpected ingress status: {result.status_code} != {expected}")
            return result

        check("/results/", site, 200 if enabled else 403)
        check("/v1/me", site, 401 if enabled else 403)
        check("/results/", {**forged, "Host": "wrong.example.test"}, 403)
        check("/results/", {**forged, "Origin": SITE}, 403)
        check("/results/", {"Host": host, "Origin": local}, 403)
        check("/results/", {**site, "Sec-Fetch-Site": "cross-site"}, 403)
        check("/v1/feedback", {"Host": host}, 403, write=True)
        if enabled:
            check("/v1/feedback", site, 401, write=True)
            result = check(f"/v1/feedback/{user.record}/status", {**site, **user.headers}, 200)
            if result.json().get("status") != "pending":
                raise ValueError("external ingress did not preserve personal state")
