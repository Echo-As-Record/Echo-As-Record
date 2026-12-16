"""Offline acceptance on a fresh next:1 host split without models or a private SDK."""

import http.client
import io
import json
import os
import subprocess
import tempfile
import wave
from pathlib import Path

from accept_restricted_reader import (
    BASE,
    CMD,
    CONTROLS,
    PACKAGE,
    PORT,
    READER,
    ROOT,
    api,
    check_queries,
    cli,
    document,
    enable,
    fingerprint,
    running,
)

PACK = Path("/recording.earpack")
KEY = "recording_upload"
OLD = "/v1/recording-uploads"
CURRENT = "/v1/client-support/recording-receipts"


def processor(operation, target=KEY, *, reject=False, uid=0):
    result = subprocess.run(
        [*CMD, "processor", operation, target],
        user=uid,
        group=uid,
        extra_groups=(),
        capture_output=True,
        timeout=60,
    )
    assert (result.returncode != 0) == reject, result.stderr
    return result.stdout


def upload(token, *, duplicate):
    wav = io.BytesIO()
    with wave.open(wav, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\x00" * 128000)
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    try:
        conn.request(
            "POST",
            OLD,
            wav.getvalue(),
            {
                "Origin": f"http://127.0.0.1:{PORT}",
                "Authorization": "Bearer " + token,
                "Content-Type": "audio/wav",
                "X-Recording-Started-At": "2026-01-01T00:00:00Z",
            },
        )
        reply = conn.getresponse()
        assert reply.status == (200 if duplicate else 202), reply.status
        item = json.loads(reply.read())
        assert item["state"] == "queued" and item["duplicate"] is duplicate
        return item["id"]
    finally:
        conn.close()


def check(users, *, present):
    for name in ("alpha", "bravo"):
        token = users[name]
        settings = {item["id"]: item for item in document(CONTROLS, token)["modules"]}
        assert (KEY in settings) == present
        if not present:
            for path in (OLD, CURRENT):
                api(token, path, status=404)
    api(None, f"/results/module-assets/{KEY}/recording.js", status=200 if present else 404)
    check_queries(users["alpha"], READER, True)


def check_synthetic_media():
    """Separate fixture using accept_guards' synthetic recognizer, never real models."""
    broker = Path("/run/ear-next/broker.sock")
    processor("install", PACK)
    processor("enable")
    root = BASE / "processors" / (KEY + ".enabled") / "runtimes" / KEY
    script = root / "broker.py"
    # Reject even a one-bit modification before the privileged service starts.
    original = script.read_bytes()
    script.write_bytes(original + b"\n")
    assert subprocess.run(CMD, capture_output=True, timeout=30).returncode != 0
    assert not broker.exists()
    script.write_bytes(original)
    users = {}
    with running(users):
        assert broker.is_socket()
        for phase in ("speech", "ambient"):
            out = subprocess.check_output(
                [root / "isolated/recognize", "--check", "cpu-cpu-cpu", "--ear-stage", phase],
                user=10011,
                group=10011,
                extra_groups=(),
                stdin=subprocess.DEVNULL,
                env={},
                timeout=30,
            )
            assert out.strip() == phase.encode()
    processor("disable")
    with running(users):
        assert not broker.exists()
    processor("uninstall")
    print("detached synthetic CPU service: PASS")


def main():
    if (
        not __debug__
        or os.getuid()
        or os.getenv("EAR_DISPOSABLE_CONTAINER") != "yes"
        or os.path.lexists(BASE)
        or not (ROOT / "native-processor.json").is_file()
        or not Path("/.dockerenv").is_file()
        or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}
    ):
        raise RuntimeError("requires fresh networkless disposable split container")
    for name in ("ear_adapter", "ear_recording_attribution", "recording.js", "*.earpack"):
        assert not list(ROOT.rglob(name)), name
    before = fingerprint({READER: PACKAGE})
    if (ROOT / "module-grants.json").exists():
        assert os.getenv("EAR_SYNTHETIC_CPU") == "yes"
        check_synthetic_media()
        assert fingerprint({READER: PACKAGE}) == before
        return
    # Keep normal CI small. EAR_UPGRADE_IMAGE_MIB=144 exercises slow image copies
    # and hashes; each account gets a private copy, including the previous image.
    mib = int(os.getenv("EAR_UPGRADE_IMAGE_MIB", "1"))
    if not 1 <= mib <= 256:
        raise ValueError("expected 1..256 MiB per account image")
    template = ROOT / "rootfs"
    assert template.resolve(strict=True) == template
    with tempfile.NamedTemporaryFile(dir=template, suffix=".dat", delete_on_close=False) as f:
        marker = Path(f.name)
        assert marker.resolve(strict=True).parent == template
        f.write(b"A")
        f.truncate(mib << 20)
        f.close()
        check_upgrade(marker)
    assert fingerprint({READER: PACKAGE}) == before
    print("independent recording processor: PASS")


def account_images(marker, version):
    """Prove the real supervisor switched each existing image, not just the template."""
    lanes = {}
    for root in (BASE / "pool").iterdir():
        if root.name.isdecimal():
            copy = root / marker.name
            assert copy.stat().st_size == marker.stat().st_size
            with copy.open("rb") as stream:
                assert stream.read(1) == version
            lanes[root.name] = ((root / "state").stat().st_ino, (root / "grants").stat().st_ino)
    return lanes


def check_upgrade(marker):
    users = {}
    cli("install", PACKAGE)
    cli("enable", READER)
    with running(users):
        processor("install", PACK, reject=True)
        for account in users.values():
            enable(account, READER)
        check(users, present=False)
    processor("install", PACK, reject=True, uid=10011)
    processor("install", PACK)
    assert not json.loads(processor("info"))["enabled"]
    processor("install", PACK, reject=True)
    with running(users):
        check(users, present=False)
    processor("enable")
    processor("uninstall", reject=True)
    with running(users):
        check(users, present=True)
        processor("disable", reject=True)
        token = users["alpha"]
        enable(token, KEY)
        receipt = upload(token, duplicate=False)
        first = document(f"{CURRENT}/{receipt}", token)
        assert first == document(f"{OLD}/{receipt}", token)
        api(users["bravo"], f"{CURRENT}/{receipt}", status=404)
    processor("disable")
    processor("uninstall")
    assert not json.loads(processor("info"))["installed"]
    with running(users):
        check(users, present=False)
    processor("install", PACK)
    processor("enable")
    lanes = account_images(marker, b"A")
    assert len(lanes) == len(users) == 5
    # Only the inert image data changes, while stopped. The processor and the
    # queued recording stay on their original profile across both launches.
    with marker.open("r+b") as stream:
        stream.write(b"B")
    for phase in ("account image upgrade", "same-image restart"):
        with running(users):
            check(users, present=True)
            for name, account in users.items():
                if name != "alpha":
                    check_queries(account, READER, True)
            assert document(f"{CURRENT}/{receipt}", token) == first
            assert document(f"{OLD}/{receipt}", token) == first
            api(users["bravo"], f"{CURRENT}/{receipt}", status=404)
            assert upload(token, duplicate=True) == receipt
            assert not document(f"{CONTROLS}/{KEY}", users["bravo"])["enabled"]
        assert account_images(marker, b"B") == lanes
        print(f"{phase}: PASS")


if __name__ == "__main__":
    main()
