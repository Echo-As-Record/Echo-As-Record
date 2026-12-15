"""Run ONLY in the disposable, networkless test container; never against a live instance."""

import http.client
import json
import os
import signal
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path("/opt/ear")
BASE = Path("/var/lib/ear")
RUNTIME = "/v1/settings/account-runtime"


def request(port, path, token=None, body=None, *, reject=False):
    headers = {"Origin": f"http://127.0.0.1:{port}"}
    if token:
        headers["Authorization"] = "Bearer " + token
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
    try:
        if body is None:
            conn.request("GET", path, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            conn.request("POST", path, json.dumps(body), headers)
        reply = conn.getresponse()
        raw = reply.read()
        if reply.status >= 300:
            if reject and reply.status in (401, 403):
                return None
            raise RuntimeError(f"{path}: {reply.status}")
        assert not reject, "accepted credentials from another instance"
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


@contextmanager
def running(root, base, port, uid, first, users):
    command = [root / "python/bin/python3.12", "-IBS", root / "restricted.py"]
    child = subprocess.Popen(command)
    try:
        wait(child, lambda: request(port, "/health/live") is not None)
        launcher = root / "runtimes/recording_upload/isolated/recognize"
        for phase in ("speech", "ambient"):
            output = subprocess.check_output(
                [launcher, "--check", "cpu-cpu-cpu", "--ear-stage", phase],
                user=uid,
                group=uid,
                extra_groups=(),
                stdin=subprocess.DEVNULL,
                env={},
                timeout=120 if root != ROOT and phase == "speech" else 15,
            )
            assert output.strip() == phase.encode()
        owner = json.loads((base / "home/ear-portable/handoff/owner.json").read_bytes())[
            "credential"
        ]
        if not users:
            for name in ("samplea", "sampleb"):
                token = request(port, "/v1/settings/accounts", owner, {"subject": name})[
                    "credential"
                ]
                users.append((name, token))
                request(port, RUNTIME, token, {})
        for name, token in users:
            wait(child, lambda token=token: request(port, RUNTIME, token)["state"] == "ready")
            assert request(port, "/v1/me", token)["subject"] == name
            assert request(port, "/v1/web-views", token)
        lanes = [p for p in (base / "pool").iterdir() if p.name.isdecimal()]
        assert len(lanes) == 2 and {(p / "state").stat().st_uid for p in lanes} == {
            first,
            first + 1,
        }
        assert (base / "link/control.sock").stat().st_gid == uid
        assert subprocess.run(command, stderr=subprocess.DEVNULL, timeout=10).returncode != 0
        print("two accounts and both confined synthetic CPU phases ready", port, flush=True)
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        assert child.wait(timeout=160) == 0


def main():
    named = Path("/var/lib/ear-next")
    if (
        BASE.exists()
        or named.exists()
        or os.getenv("EAR_DISPOSABLE_CONTAINER") != "yes"
        or os.getuid() != 0
    ):
        raise RuntimeError("requires fresh disposable test container")
    a, b = [], []
    default = ROOT, BASE, 18186, 10001, 200000, a
    other = Path("/opt/ear-next"), named, 18187, 10011, 500000, b
    with running(*default):
        for _ in range(2):
            with running(*other):
                request(18186, "/v1/me", b[0][1], reject=True)
                request(18187, "/v1/me", a[0][1], reject=True)
                for uid, base, media in (
                    (10001, named, "ear-next"),
                    (10011, BASE, "ear-recording"),
                ):
                    subprocess.run(
                        [ROOT / "python/bin/python3.12", "-IBS", "-c", DENIED, base, media],
                        user=uid,
                        group=uid,
                        extra_groups=(),
                        timeout=5,
                        check=True,
                    )
            assert request(18186, "/v1/me", a[0][1])["subject"] == "samplea"
    with running(*other) as child, running(*default):
        assert request(18187, "/v1/me", b[0][1])["subject"] == "samplea"
        # Only the named instance should move; its original UID lanes, account
        # bindings and direct children (including the recording broker) survive.
        processes = Path(f"/proc/{child.pid}/task/{child.pid}/children")
        before = set(processes.read_text().split())
        site = named / "home/ear-portable/config.toml"
        with site.open("x") as stream:
            stream.write("[server]\nport = 20001\n")
            os.fchmod(stream.fileno(), 0o600)
            os.fchown(stream.fileno(), 10011, 10011)
        child.send_signal(signal.SIGHUP)
        wait(child, lambda: request(20001, "/health/live") is not None)
        assert before and set(processes.read_text().split()) == before
        for name, token in b:
            assert request(20001, "/v1/me", token)["subject"] == name
            assert request(20001, RUNTIME, token)["state"] == "ready"
        request(20001, "/v1/me", a[0][1], reject=True)
        assert request(18186, "/v1/me", a[0][1])["subject"] == "samplea"
    print("parallel restart and cross-instance denials passed", flush=True)


DENIED = """
import os, socket, sys
base, media = sys.argv[1:]
for operation in [lambda:os.stat(base+'/home/ear-portable'),
                  lambda:socket.socket(socket.AF_UNIX).connect(base+'/link/control.sock'),
                  lambda:socket.socket(socket.AF_UNIX,socket.SOCK_SEQPACKET).connect('/run/'+media+'/broker.sock')]:
    try: operation()
    except PermissionError: pass
    else: raise AssertionError('cross-instance access')
"""


if __name__ == "__main__":
    main()
