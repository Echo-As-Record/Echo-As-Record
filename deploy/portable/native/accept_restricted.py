"""Run ONLY in the disposable, networkless test container; never against a live instance."""

import http.client
import json
import os
import subprocess
import time
from pathlib import Path

ROOT = Path("/opt/ear")
BASE = Path("/var/lib/ear")
RUNTIME = "/v1/settings/account-runtime"


def request(path, token=None, body=None):
    headers = {"Origin": "http://127.0.0.1:18186"}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection("127.0.0.1", 18186, timeout=8)
    try:
        if body is None:
            conn.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            conn.request("POST", path, json.dumps(body), headers)
        reply = conn.getresponse()
        raw = reply.read()
        if reply.status >= 300:
            raise RuntimeError(f"{path}: {reply.status}")
        return json.loads(raw)
    finally:
        conn.close()


def wait(child, probe):
    end = time.monotonic() + 90
    while time.monotonic() < end and child.poll() is None:
        try:
            if probe():
                return
        except ConnectionRefusedError:
            pass
        time.sleep(0.25)
    raise RuntimeError("instance did not reach expected state")


def main():
    if BASE.exists() or os.getenv("EAR_DISPOSABLE_CONTAINER") != "yes" or os.getuid() != 0:
        raise RuntimeError("requires fresh disposable test container")
    users = []
    for cycle in range(2):
        child = subprocess.Popen([ROOT / "python/bin/python3.12", "-IBS", ROOT / "restricted.py"])
        try:
            wait(child, lambda: request("/health/live") is not None)
            launcher = ROOT / "runtimes/recording_upload/isolated/recognize"
            for phase in ("speech", "ambient"):
                output = subprocess.check_output(
                    [launcher, "--check", "cpu-cpu-cpu", "--ear-stage", phase],
                    user=10001,
                    group=10001,
                    extra_groups=(),
                    stdin=subprocess.DEVNULL,
                    env={},
                    timeout=15,
                )
                assert output.strip() == phase.encode()
            print("confined CPU proxy reached both synthetic phases", flush=True)
            owner = json.loads((BASE / "home/ear-portable/handoff/owner.json").read_bytes())[
                "credential"
            ]
            if not cycle:
                for name in ("samplea", "sampleb"):
                    token = request("/v1/settings/accounts", owner, {"subject": name})["credential"]
                    users.append((name, token))
                    request(RUNTIME, token, {})
            for name, token in users:
                wait(child, lambda token=token: request(RUNTIME, token)["state"] == "ready")
                assert request("/v1/me", token)["subject"] == name
                assert request("/v1/web-views", token)
            lanes = [p for p in (BASE / "pool").iterdir() if p.name.isdecimal()]
            assert len(lanes) == 2 and len({(p / "state").stat().st_uid for p in lanes}) == 2
            print("two accounts ready, cycle", cycle, flush=True)
        finally:
            if child.poll() is None:
                child.terminate()
            result = child.wait(timeout=160)
        assert result == 0


if __name__ == "__main__":
    main()
