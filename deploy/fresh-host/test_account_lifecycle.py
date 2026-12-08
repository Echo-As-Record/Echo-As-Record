"""Fresh-v2 authorization seam. Real generation flock; no services, sockets, GPU or Docker."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "account-runtime"))
try:
    import accounts
    import offline_execution_lock as lock
    import pg_transport
    import recording_profile
    import release
finally:
    del sys.path[:2]


@pytest.mark.parametrize("case", ["new", "busy", "different-api", "different-target", "lock-drift"])
def test_activate_preserves_v2_identity_and_maintenance_lock(tmp_path, monkeypatch, case):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(lock, "_HOST", os.geteuid())
    root = tmp_path / "fresh"
    host = root / "host"
    host.mkdir(parents=True, mode=0o700)
    pin = lock.initialize_fresh_lock(host)
    for leaf in ("lanes", "slot"):
        (host / leaf).mkdir(mode=0o700)
    rel = root / "mapped-release"
    rel.mkdir()
    (rel / "sealed.json").touch()
    (tmp_path / ".config/systemd/user").mkdir(parents=True)
    site = {"name": "ear-test", "model_bases": ["https://synthetic.invalid"]}
    receipt = {
        "site": site,
        "lock": pin,
        "containers": {"api": ["a", "i"], "pg": ["pg", "db"]},
        "docker": {"target": {"daemon_name": "fixture"}},
    }
    binding = dict(
        version=2,
        installation_mode="fresh",
        api_container_id="a",
        api_image_id="i",
        fresh_docker=receipt["docker"]["target"],
        **pin,
    )
    if case == "different-api":
        binding["api_container_id"] = "other"
    if case == "different-target":
        binding["fresh_docker"] = {}
    if case == "lock-drift":
        binding["smoke_inode"] = pin["smoke_inode"] + 1
    for name, data in (
        ("binding", binding),
        ("assembly", {"trusted_network_no_docker": False}),
        ("pg-transport", {"version": 1}),
    ):
        (host / f"{name}.json").write_text(json.dumps(data))
    events = []

    def locked(action):
        events.append(action)
        assert lock.acquire_fresh_lock(host, pin) is None, "preparation escaped generation lock"

    def run(argv, **kw):
        if argv[0] == "systemctl":
            if "--property=FragmentPath" in argv:
                return str(tmp_path / ".config/systemd/user/ear-test-accounts.service")
            return "active" if "is-active" in argv else ""
        if argv == ["synthetic-reconcile"]:
            fd = lock.acquire_fresh_lock(host, pin)
            assert fd is not None, "one-shot child needs to re-acquire the SAME generation lock"
            os.close(fd)
            return json.dumps({"status": "done"})
        if "from fresh_provision_loop import command;" in argv[3]:
            return json.dumps(["synthetic-reconcile"])
        return ""

    def require(ok, why):
        if not ok:
            raise ValueError(why)

    def write_new(path, data):
        locked("write")
        with path.open("x") as f:
            json.dump(data, f)

    def write_receipt(path, data):
        if path.name != "account-service.json":
            write_new(path, data)
        else:
            with path.open("x") as f:
                json.dump(data, f)

    core = SimpleNamespace(
        require=require,
        read_private=lambda p: json.loads(p.read_bytes()),
        write_new=write_receipt,
        user_unit_absent=lambda _: True,
        REPO=tmp_path,
        PUBLIC="http://127.0.0.1:18186",
        NATS="synthetic",
        run=run,
    )
    monkeypatch.setattr(release, "prepare", lambda *_: None)
    monkeypatch.setattr(recording_profile, "reviewed_recording", lambda *_: locked("recording"))
    monkeypatch.setattr(
        pg_transport, "ensure", lambda *_: (locked("pg"), {"loopback_port": 1234})[1]
    )

    def docker(*args):
        locked("docker")
        return "x" * 64

    fd = lock.acquire_fresh_lock(host, pin) if case == "busy" else None
    try:
        if case == "new":
            assert (
                accounts.activate(root, receipt, "reviewed", docker, core)["recording_dispatch"]
                is False
            )
            cfg = json.loads((host / "account-only.json").read_bytes())
            assert (
                cfg.keys() == {"version", "enabled", "inventory"}
                and "max_lanes" not in cfg["inventory"]
            )
        else:
            with pytest.raises(ValueError):
                accounts.activate(root, receipt, "reviewed", docker, core)
            assert not events and not (host / "activation.intent").exists()
    finally:
        if fd is not None:
            os.close(fd)
    assert lock.fresh_lock_fields(host, pin) == pin
