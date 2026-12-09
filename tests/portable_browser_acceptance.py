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


def exercise(chrome, port, owner_file):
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
    print("PASS: two WebUI initializations, independent switches, feedback replay and crossed IDs")
    return users
