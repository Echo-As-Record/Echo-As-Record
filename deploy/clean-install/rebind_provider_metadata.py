"""Explicit stopped-clean administrative allowlist rebind; never initialize state.
Run prepare/apply as root, host as UID1000 using the new release interpreter.
All old receipts must exist and validate. Keep plan identity, journal, layout,
spool, account lifecycle, slot and credentials. Backup precedes every write.
"""

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path("/home/aytony/ear-c32-clean")
OUT = ROOT / "receipt/provider-wiring"
BACK = OUT / "before"
URLS = ["https://synthetic.invalid:19443/v1", "https://newapi.server.aytony.cn/v1"]
OLD = ["https://synthetic.invalid/v1"]


def encode(x):
    return (
        json.dumps(x, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
        + "\n"
    ).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read(p):
    return json.loads(p.read_bytes())


def replace(p, raw):
    if not isinstance(raw, bytes):
        raw = encode(raw)
    st = p.stat()
    assert p.is_file() and not p.is_symlink()
    before = BACK / p.relative_to(ROOT)
    before.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not before.exists():
        before.write_bytes(p.read_bytes())
        before.chmod(0o600)
    tmp = p.with_name(p.name + ".provider-rebind")
    with tmp.open("xb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, st.st_mode & 0o777)
    if os.geteuid() == 0:
        os.chown(tmp, st.st_uid, st.st_gid)
    tmp.replace(p)
    fd = os.open(p.parent, os.O_DIRECTORY)
    os.fsync(fd)
    os.close(fd)


def journal_state():
    result = {}
    for p in sorted((ROOT / "host/lanes").glob("*/plan.json")):
        subject = p.parent.name
        j = ROOT / "mapped/resources" / subject / "gateway-journal"
        result[subject] = {}
        for name in ("journal.sqlite3", "journal.receipt.json", "gateway.lock"):
            f = j / name
            st = f.stat()
            result[subject][name] = {
                "dev": st.st_dev,
                "ino": st.st_ino,
                "sha256": sha(f.read_bytes()),
            }
    return result


def prepare():
    assert os.geteuid() == 0 and not BACK.exists()
    BACK.mkdir(mode=0o700)
    # Verify old config consistency while all clean writers have drained.
    snapshot = {"journals": journal_state(), "plans": {}}
    for p in sorted((ROOT / "host/lanes").glob("*/plan.json")):
        plan = read(p)
        snapshot["plans"][p.parent.name] = plan
    (BACK / "snapshot.json").write_bytes(encode(snapshot))
    for path in [
        ROOT / "host/inventory.json",
        ROOT / "host/assembly.json",
        ROOT / "host/binding.json",
        ROOT / "mapped/api-config/api.json",
        ROOT / "host/slot/slot.json",
    ]:
        dst = BACK / path.relative_to(ROOT)
        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copy2(path, dst)
    cfg = read(ROOT / "host/inventory.json")
    assert cfg["enabled"] and cfg["inventory"]["approved_model_base_urls"] == OLD
    cfg["enabled"] = False
    cfg["inventory"]["approved_model_base_urls"] = URLS
    replace(ROOT / "host/inventory.json", cfg)
    api = ROOT / "mapped/api-config/api.json"
    doc = read(api)
    assert doc["approved_model_base_urls"] == OLD
    doc["approved_model_base_urls"] = URLS
    raw = encode(doc)
    replace(api, raw)
    p = ROOT / "host/binding.json"
    doc = read(p)
    doc["api_config_sha256"] = sha(raw)
    replace(p, doc)
    # Host updater only needs host metadata, never mapped secrets or snapshots.
    host = BACK / "host"
    os.chown(BACK, 1000, 1000)
    os.chown(host, 1000, 1000)
    for p in host.rglob("*"):
        os.chown(p, 1000, 1000)
    print("allowlist updated under disabled inventory; original backups retained")


def apply():
    assert os.geteuid() == 0
    assert journal_state() == read(BACK / "snapshot.json")["journals"]
    assert read(ROOT / "host/inventory.json")["enabled"] is False
    for p in sorted((ROOT / "host/lanes").glob("*/plan.json")):
        subject = p.parent.name
        lane = ROOT / "mapped/resources" / subject
        writer_path = lane / "gateway-writer/writer.json"
        writer = read(writer_path)
        assert writer["approved_base_urls"] == OLD
        config = {
            "recording": read(lane / "recording-config/recording.json"),
            "extraction": read(lane / "extraction-config/extraction.json"),
            "writer": writer,
        }
        intent_path = lane / "worker-runtime.intent.json"
        receipt_path = lane / "worker-runtime.json"
        intent = read(intent_path)
        receipt = read(receipt_path)
        assert intent["claim"] == receipt["claim"] == read(p)["claim"]
        assert (
            intent["configuration_sha256"] == receipt["configuration_sha256"] == sha(encode(config))
        )
        assert receipt["intent_sha256"] == sha(intent_path.read_bytes())
        assert all(
            sha((lane / name).read_bytes()) == digest for name, digest in receipt["files"].items()
        )
        writer["approved_base_urls"] = URLS
        new_writer = encode(writer)
        config["writer"] = writer
        digest = sha(encode(config))
        intent["configuration_sha256"] = digest
        receipt["configuration_sha256"] = digest
        receipt["intent_sha256"] = sha(encode(intent))
        receipt["files"]["gateway-writer/writer.json"] = sha(new_writer)
        replace(writer_path, new_writer)
        replace(intent_path, intent)
        replace(receipt_path, receipt)
    assert journal_state() == read(BACK / "snapshot.json")["journals"]
    print("writer allowlist and exact configuration receipts rebound; journals untouched")


def host():
    assert os.geteuid() == 1000
    release = Path(read(ROOT / "receipt/prepared.json")["release"])
    sys.path.insert(0, str(release / "source/deploy/account-runtime"))
    from dataclasses import asdict
    from dataclasses import replace as dc_replace

    from octopus_mapped_launcher import load_assembly
    from provision_accounts import HostConfig, _mapped_fingerprint

    cfg = HostConfig.model_validate(read(ROOT / "host/inventory.json"))
    assert not cfg.enabled
    fingerprint = _mapped_fingerprint(cfg.inventory, ROOT / "mapped/resources")
    # Runtime write_fixed compares canonical BYTES, not only parsed JSON.
    # Rebind the existing owner along with plans; never initialize/reset slot.
    from fair_slot import FairSlot

    slot = FairSlot(ROOT / "host/slot", ())
    assert slot.pending() is None
    slot_before = (ROOT / "host/slot/slot.json").read_bytes()
    owner_path = ROOT / "host/managed-runtime-owner.json"
    owner = read(owner_path)
    old_fingerprints = {read(p)["fingerprint"] for p in (ROOT / "host/lanes").glob("*/plan.json")}
    info = (ROOT / "host/slot").stat()
    assert old_fingerprints == {owner["inventory"]}
    assert owner == {
        "version": 1,
        "inventory": owner["inventory"],
        "slot_directory": str(ROOT / "host/slot"),
        "device": info.st_dev,
        "inode": info.st_ino,
    }
    replace(owner_path, owner | {"inventory": fingerprint})
    assert (ROOT / "host/slot/slot.json").read_bytes() == slot_before and slot.pending() is None
    base = load_assembly(ROOT / "host/assembly.json")
    for path in sorted((ROOT / "host/lanes").glob("*/plan.json")):
        plan = read(path)
        lane = path.parent
        # Rebind only the inventory digest; no new plan/claim/ports/credentials.
        plan["fingerprint"] = fingerprint
        replace(path, plan)
        services = read(lane / "services.json")
        assert services["approved_base_urls"] == OLD
        services["approved_base_urls"] = URLS
        replace(lane / "services.json", services)
        old = load_assembly(lane / "lane-launch.json")
        new = dc_replace(base, launches=old.launches)
        old_hash = sha(encode(asdict(old)))
        new_hash = sha(encode(asdict(new)))
        for name in ("gateway-intent.json", "gateway-start.intent.json", "gateway-ready.json"):
            marker = read(lane / name)
            assert marker == {
                "version": 1,
                "subject": plan["subject"],
                "claim": plan["claim"],
                "assembly_sha256": old_hash,
            }
            marker["assembly_sha256"] = new_hash
            replace(lane / name, marker)
        replace(lane / "lane-launch.json", asdict(new))
    print("same host plans/claims/ports and normal-only fences rebound; inventory remains disabled")


if __name__ == "__main__":
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("phase", choices=["prepare", "apply", "host"])
    args = ap.parse_args()
    with (ROOT / "host/managed-runtime.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        globals()[args.phase]()
