"""Two real, bundled next:1 releases. Only for a fresh, networkless disposable container."""

import hashlib
import http.client
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import wave
from contextlib import contextmanager
from pathlib import Path

ROOT = Path("/opt/ear-next")
CANDIDATE = Path("/opt/candidate")
PREVIOUS = Path("/opt/previous")
BASE = Path("/var/lib/ear-next")
HOME = BASE / "home/ear-portable"
PERSONAL = HOME / "data/personal"
OWNER = HOME / "handoff/owner.json"
PORT = 18187
RUNTIME = "/v1/settings/account-runtime"
CONTROLS = "/v1/settings/module-controls"
UPLOAD = "/v1/recording-uploads"
RECEIPTS = "/v1/client-support/recording-receipts"
COMMAND = [ROOT / "python/bin/python3.12", "-IBS", ROOT / "restricted.py"]
ACCOUNTS = ("alpha", "bravo", "charlie", "delta", "echo")


def api(path, token=None, body=None, *, method=None, expect=(200,)):
    headers = {"Origin": f"http://127.0.0.1:{PORT}"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if isinstance(body, bytes):
        headers.update(
            {"Content-Type": "audio/wav", "X-Recording-Started-At": "2026-01-01T00:00:00Z"}
        )
    elif body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body)
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    try:
        conn.request(method or ("GET" if body is None else "POST"), path, body, headers)
        response = conn.getresponse()
        assert response.status in expect, (method, response.status, expect)
        if response.status >= 300:
            return {}  # An expected denial; never log an error body.
        document = json.loads(response.read())
        assert isinstance(document, dict)
        return document
    finally:
        conn.close()


def wait(child, probe):
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline and child.poll() is None:
        try:
            if probe():
                return
        except ConnectionRefusedError:
            pass
        time.sleep(0.2)
    raise RuntimeError("instance exited or did not become ready")


def reserved_processes():
    processes = []
    for path in Path("/proc").glob("[0-9]*/status"):
        try:
            fields = dict(line.split(":", 1) for line in path.read_text().splitlines())
        except (FileNotFoundError, ProcessLookupError):
            continue
        uid = int(fields["Uid"].split()[0])
        if uid in (10011, 10012) or 500000 <= uid < 800000:
            processes.append(fields["Name"].strip())
    return processes


def released():
    # A zero return from an old launcher is not a reliable stop acknowledgement.
    pg = PERSONAL / "pg"
    assert not (pg / "pgdata/postmaster.pid").exists() and not any((pg / "run").iterdir())
    assert not any((PERSONAL / "sockets").iterdir())
    assert not any((PERSONAL / "resources").glob("*/gateway.sock"))
    assert not reserved_processes()
    control = subprocess.check_output(
        [ROOT / "postgresql/bin/pg_controldata", pg / "pgdata"],
        user=10011,
        group=10011,
        extra_groups=(),
        timeout=10,
        env={"LC_ALL": "C", "LD_LIBRARY_PATH": str(ROOT / "postgresql/lib")},
    )
    assert re.search(rb"^Database cluster state:\s*shut down$", control, re.M)


@contextmanager
def running(label):
    started = time.monotonic()
    with tempfile.TemporaryFile() as log:
        child = subprocess.Popen(COMMAND, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        stopping = None

        def request_stop():
            nonlocal stopping
            if stopping is None:
                stopping = time.monotonic()
                if child.poll() is None:
                    child.terminate()

        try:
            wait(child, lambda: api("/health/live"))
            print(label, "web ready ms", int((time.monotonic() - started) * 1000), flush=True)
            yield child, request_stop
        finally:
            request_stop()
            assert stopping is not None
            code = child.wait(timeout=190)
            log.seek(0)
            for line in log.read().decode(errors="replace").splitlines():
                if re.fullmatch(
                    r"(?:account (?:bound|ready|readiness-failed)"
                    r"|restricted shutdown|shutdown waiting)"
                    r"(?: [a-z_]+=[a-z0-9:_-]+)+",
                    line,
                ):
                    print(line, flush=True)
            print(label, "exit", code, "ms", int((time.monotonic() - stopping) * 1000), flush=True)
            assert code == 0
    released()
    print(label, "PostgreSQL shut down; no reserved processes or personal sockets", flush=True)


def identity():
    # Compare in memory. Never print a grant, login, account ID or a digest of a credential.
    pins = [BASE / ".ear-instance", OWNER, PERSONAL / "pg/cluster.json", PERSONAL / "pg/admin.pass"]
    receipts = {}
    images = {}
    for path in (BASE / "pool/.claims").iterdir():
        if path.name.startswith(".program-"):
            continue
        entry = json.loads(path.read_bytes())
        assert "transition" not in entry
        lane = BASE / "pool" / str(entry["uid"])
        images[path.name] = entry.pop("image_sha256")
        receipts[path.name] = (
            entry,
            (lane / "state").stat().st_ino,
            (lane / "grants").stat().st_ino,
        )
    assert len(receipts) == len(ACCOUNTS)
    return ([hashlib.sha256(p.read_bytes()).digest() for p in pins], receipts), images


def preferences(token):
    return {m["id"]: (m["enabled"], m["revision"]) for m in api(CONTROLS, token)["modules"]}


def seed(child):
    owner = json.loads(OWNER.read_bytes())["credential"]
    users = {}
    for name in ACCOUNTS:
        token = api("/v1/settings/accounts", owner, {"subject": name}, expect=(200, 201))[
            "credential"
        ]
        users[name] = token
        api(RUNTIME, token, {}, expect=(200, 202))
    for token in users.values():
        wait(child, lambda token=token: api(RUNTIME, token)["state"] == "ready")
    for key in ("sequential_records", "recording_upload"):
        enabled, revision = preferences(users["alpha"])[key]
        if not enabled:
            api(
                CONTROLS + "/" + key,
                users["alpha"],
                {"enabled": True, "expected_revision": revision},
                method="PUT",
            )
    enabled, revision = preferences(users["echo"])["sequential_records"]
    api(
        CONTROLS + "/sequential_records",
        users["echo"],
        {"enabled": not enabled, "expected_revision": revision},
        method="PUT",
    )
    records = {}
    for index, (name, token) in enumerate(users.items()):
        body = {
            "request_id": f"01900000-0000-7000-8000-{index + 1:012d}",
            "module": "extraction",
            "command": {
                "kind": "rule_create",
                "rule": {"scope": name, "instruction": "Synthetic isolation check"},
            },
        }
        records[name] = api("/v1/feedback", token, body, expect=(202,))["feedback_id"]
    return users, records, {name: preferences(token) for name, token in users.items()}


def verify(users, records, settings):
    for name, token in users.items():
        assert api("/v1/me", token)["subject"] == name
        assert api(RUNTIME, token)["state"] == "ready"
        assert preferences(token) == settings[name]
        for other, fid in records.items():
            status = api(
                f"/v1/feedback/{fid}/status", token, expect=(200,) if other == name else (404,)
            )
            if name == other:
                assert status["status"] == "pending"
    token = users["alpha"]
    assert api("/v1/source-timeline", token) == api(
        "/v1/apps/sequential_records/source-timeline", token
    )
    assert len(list((PERSONAL / "sockets").glob("*.sock"))) == len(users)
    print(
        "five original logins, preferences, five feedback reads and 20 cross-account denials OK",
        flush=True,
    )


def upload_during_stop(child, request_stop, token):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(128000))
    body = audio.getvalue()
    with socket.create_connection(("127.0.0.1", PORT), timeout=10) as conn:
        addr = f"127.0.0.1:{PORT}"
        conn.sendall(
            (
                f"POST {UPLOAD} HTTP/1.1\r\nHost: {addr}\r\nOrigin: http://{addr}\r\n"
                f"Authorization: Bearer {token}\r\nContent-Length: {len(body)}\r\n"
                "X-Recording-Started-At: 2026-01-01T00:00:00Z\r\nContent-Type: audio/wav\r\n"
                "Expect: 100-continue\r\nConnection: close\r\n\r\n"
            ).encode()
        )
        with conn.makefile("rb") as stream:
            assert stream.readline().startswith(b"HTTP/1.1 100 ")
            assert stream.readline() == b"\r\n"
        conn.sendall(body[:64])
        request_stop()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", PORT), timeout=1):
                    time.sleep(0.05)
            except ConnectionRefusedError:
                break
        else:
            raise RuntimeError("listener did not stop accepting connections")
        assert child.poll() is None
        conn.sendall(body[64:])
        with http.client.HTTPResponse(conn) as response:
            response.begin()
            assert response.status == 202, response.status
            reply = json.loads(response.read())
        assert reply["state"] == "queued" and not reply["duplicate"]
    print("old listener closed before body completion; pending upload returned 202", flush=True)
    return body, reply["id"]


def interrupt_restore(mode):
    # Dedicated destructive fixture. Stop only this launcher's Popen, never a PID from /proc.
    # Do not attempt a restart or endpoint repair. The disposable container owns all remnants.
    sockets = PERSONAL / "sockets"
    with tempfile.TemporaryFile() as log:
        child = subprocess.Popen(COMMAND, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        try:
            wait(child, lambda: any(sockets.glob("*.sock")))
            count = len(list(sockets.glob("*.sock")))
            assert 0 < count < len(ACCOUNTS)
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", PORT)) != 0
        finally:
            child.terminate()
            code = child.wait(timeout=190)
        log.seek(0)
        failed_signal = b"role=app stage=drain reason=signal code=-15 " in log.read()
    # Distinguish a momentary exit race from services still running after the parent left.
    deadline = time.monotonic() + 3
    while reserved_processes() and time.monotonic() < deadline:
        time.sleep(0.1)
    processes = reserved_processes()
    endpoints = len(list(sockets.glob("*.sock")))
    gateways = len(list((PERSONAL / "resources").glob("*/gateway.sock")))
    print(
        mode,
        "sockets at stop",
        count,
        "exit",
        code,
        "reported app TERM",
        failed_signal,
        "postgres processes",
        processes.count("postgres"),
        "NATS",
        processes.count("nats-server"),
        "storage sockets left",
        endpoints,
        "gateway sockets left",
        gateways,
        flush=True,
    )
    if processes or endpoints or gateways:
        assert mode == "interrupt-old" or code != 0, "candidate falsely reported clean shutdown"
        print("unclean stop: refusing handoff; discard disposable fixture", flush=True)
        raise SystemExit(2)
    released()
    assert code == 0
    print("clean stop during restore; no further switch attempted", flush=True)


def startup_conflict(port, location):
    with socket.socket() as conflict:
        conflict.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        conflict.bind(("127.0.0.1", port))
        conflict.listen()
        failed = subprocess.run(COMMAND, stdin=subprocess.DEVNULL, capture_output=True, timeout=90)
        assert failed.returncode != 0 and b"Address already in use" not in failed.stderr
        assert location in failed.stderr
    released()


def main():
    if not (
        __debug__
        and os.getuid() == 0
        and os.getenv("EAR_DISPOSABLE_CONTAINER") == "yes"
        and Path("/.dockerenv").is_file()
        and {p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
        and not os.path.lexists(BASE)
        and not os.path.lexists(PREVIOUS)
    ):
        raise RuntimeError("requires a fresh disposable networkless container")
    old, new, mode = sys.argv[1:]
    assert old != new and mode in ("upgrade", "partial", "interrupt-old", "interrupt-new")
    for root, rev in ((ROOT, old), (CANDIDATE, new)):
        assert root.resolve(strict=True) == root and re.fullmatch("[a-f0-9]{40}", rev)
        assert (root / "SOURCE_COMMIT").read_text().strip() == rev
        assert (root / "python/lib/python3.12/ear-instance.txt").read_text() == "next:1\n"
        assert not (root / "device-packages").exists()
    with running("old") as (child, request_stop):
        users, records, settings = seed(child)
        verify(users, records, settings)
        state, previous = identity()
        assert len(set(previous.values())) == 1
        audio, receipt = upload_during_stop(child, request_stop, users["alpha"])
    assert identity() == (state, previous)
    if mode == "interrupt-old":
        return interrupt_restore(mode)
    ROOT.rename(PREVIOUS)
    CANDIDATE.rename(ROOT)
    if mode == "interrupt-new":
        return interrupt_restore(mode)
    startup_conflict(PORT, b"web_listener.py")
    assert identity() == (state, previous)
    print("candidate port conflict refused before account image change", flush=True)
    if mode == "partial":
        # Reserve the second broker's loopback port, not a database or a grant file.
        plan = PERSONAL / "resources/bravo/plan.json"
        startup_conflict(json.loads(plan.read_bytes())["nats_port"], b"jetstream.py")
        current, partial = identity()
        assert current == state and len(set(partial.values())) == 2
        assert sum(partial[key] != previous[key] for key in previous) == 1
        print("second broker unavailable: one image changed, clean teardown; retry same release")
    upgraded = None
    for phase in ("candidate", "restart"):
        with running(phase):
            verify(users, records, settings)
            current, images = identity()
            assert current == state
            assert len(set(images.values())) == 1
            assert all(images[key] != previous[key] for key in previous)
            history = list((BASE / "pool/.claims").glob(".program-*/previous"))
            print("retained prior lane images", len(history), flush=True)
            if phase == "candidate":
                upgraded = images
            else:
                assert images == upgraded
            for route in (UPLOAD, RECEIPTS):
                path = route + "/" + receipt
                item = api(path, users["alpha"])
                assert item["state"] == "queued" and item["attempts"] == 0
                api(path, users["bravo"], expect=(404,))
            duplicate = api(UPLOAD, users["alpha"], audio)
            assert duplicate["duplicate"] and duplicate["id"] == receipt
            print(
                "five images verified; original credentials, state, grants and upload retained",
                flush=True,
            )
    print("restricted release transition PASS", flush=True)


if __name__ == "__main__":
    main()
