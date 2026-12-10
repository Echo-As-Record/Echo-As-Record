"""Disposable proof: two real service leases are stopped and their volume is exclusive."""

import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, "/opt")
import backend
import ledger


def main():
    os.umask(0o077)
    backend.check_supervisor()
    request = json.load(sys.stdin)
    claim, grant = request["claim"], request["grant"]
    receipt = ledger.CLAIMS / claim
    before = json.loads(receipt.read_bytes())
    uid = before["uid"]
    root = backend._service_root(uid)
    pins = [(root / name).stat().st_ino for name in ("state", "grants", "grants/lane.json")]
    target = Path("/tmp/updated")
    shutil.copytree(backend.TEMPLATE, target)
    (target / "version").write_bytes(b"new application")
    backend.TEMPLATE = target
    image = ledger.runtime_digest(target)
    assert image != before["image_sha256"]
    transfer = ledger._transfer

    def interrupt(source, destination):
        transfer(source, destination)
        raise InterruptedError

    ledger._transfer = interrupt
    try:
        ledger.bind(claim, grant, True, image)
    except InterruptedError:
        pass
    else:
        raise AssertionError("did not enter upgrade")
    finally:
        ledger._transfer = transfer
    assert json.loads(receipt.read_bytes())["target"] == image
    assert ledger.bind(claim, grant, True, image) == uid
    assert ledger.runtime_digest(root) == image
    assert pins == [(root / name).stat().st_ino for name in ("state", "grants", "grants/lane.json")]
    assert json.loads(receipt.read_bytes()) == before | {"image_sha256": image}
    print("PASS: interrupted image transition retained the private volume and grant")


if __name__ == "__main__":
    main()
