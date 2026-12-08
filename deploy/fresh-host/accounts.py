"""Explicitly enroll only the account provisioner, never the recording dispatcher."""

import json
import os
import re
from pathlib import Path


def activate(root, receipt, contract, docker, core):
    from offline_execution_lock import acquire_fresh_lock, fresh_lock_fields
    from pg_transport import ensure
    from recording_profile import reviewed_recording
    from release import prepare

    host = root / "host"
    rel = root / "mapped-release"
    scripts = rel / "source/deploy/account-runtime"
    py = rel / "rootfs/usr/bin/python3"
    site = receipt["site"]
    stamp = host / "account-service.json"
    unit_name = site["name"] + "-accounts.service"
    unit = Path.home() / ".config/systemd/user" / unit_name
    entry = scripts / "fresh_provision_loop.py"
    unit_text = f"""[Unit]
Description=Ear account-only provisioner (no recording dispatch)
[Service]
Type=exec
ExecStart={py} -E -s -B {entry} {host}
UMask=0077
Restart=no
KillMode=mixed
TimeoutStopSec=infinity
[Install]
WantedBy=default.target
"""

    def ctl(*a):
        return core.run(["systemctl", "--user", *a])

    def frozen(script, *args, data=None):
        return core.run(
            [
                py,
                "-IB",
                "-c",
                "import sys,json;from pathlib import Path;sys.path.insert(0,sys.argv[1]);" + script,
                scripts,
                *args,
            ],
            data=data,
        )

    # Verify release and root gate before accessing the profile, password, or publishing config.
    core.require((rel / "sealed.json").is_file(), "run bootstrap first")
    binding = core.read_private(host / "binding.json")
    core.require(
        binding.get("version") == 2
        and binding.get("installation_mode") == "fresh"
        and fresh_lock_fields(host, binding) == receipt["lock"]
        and (binding.get("api_container_id"), binding.get("api_image_id"))
        == tuple(receipt["containers"]["api"])
        and binding.get("fresh_docker") == receipt["docker"]["target"],
        "account-only binding does not match installed generation",
    )
    if os.path.lexists(host / "earlink-migration.json"):
        from earlink_cutover import digest, read, verify_release

        wal = core.read_private(host / "earlink-migration.json")
        done = core.read_private(host / "earlink-migration-prepared.json")
        core.require(
            binding.get("lifecycle_profile") == "account-purge-earlink-v1"
            and done
            == {
                "generation": binding["device_purge_generation"],
                "api": binding["api_container_id"],
                "wal": digest(read(host / "earlink-migration.json", 0o600)),
            }
            and wal["generation"] == done["generation"],
            "incomplete EarLink cutover",
        )
        verify_release(root, wal)
    else:
        prepare(core.REPO, root, core.run)
    lanes = host / "lanes"
    try:
        frozen("from clean_network_guard import guard;guard(Path(sys.argv[2]),fresh=True)", lanes)
    except ValueError as e:
        raise ValueError(
            "current-generation network gate denied; check root enrollment, sudoers and rules"
        ) from e
    if stamp.exists():
        core.require(
            core.read_private(stamp) == {"version": 1, "unit": unit_name, "scope": "account-only"}
            and unit.read_text() == unit_text
            and ctl("show", "--property=FragmentPath", "--value", unit_name) == str(unit)
            and not ctl("show", "--property=DropInPaths", "--value", unit_name)
            and ctl("show", "--property=NeedDaemonReload", "--value", unit_name) == "no"
            and ctl("is-active", unit_name) == "active",
            "account provisioner unavailable: no automatic recovery",
        )
        return {
            "stage": "account-provisioner-active",
            "account_readiness": "check authenticated account status",
            "recording_dispatch": False,
        }
    core.require(
        contract is not None,
        "an independently reviewed private --recording-contract is required",
    )
    core.require(
        not any(lanes.iterdir())
        and not any((host / "slot").iterdir())
        and all(
            not os.path.lexists(p)
            for p in (
                host / "activation.intent",
                host / "account-only.json",
                host / "admitted-assembly.json",
                unit,
            )
        )
        and core.user_unit_absent(unit_name),
        "partial or occupied admission; refusing to adopt/retry",
    )
    held_lock = acquire_fresh_lock(host, receipt["lock"])
    if held_lock is None:
        raise ValueError("another execution or maintenance caller is active")
    try:
        # bootstrap already pinned the PG transport and registered its port. Never
        # let enable-accounts silently create another transport after a missing receipt.
        core.read_private(host / "pg-transport.json")
        settings = reviewed_recording(contract, docker)
        db = ensure(root, receipt, docker, core)
        secret = docker("exec", receipt["containers"]["pg"][0], "sh", "-ec", "cat /run/pg-password")
        core.require(
            re.fullmatch("[A-Za-z0-9_-]{48,128}", secret), "invalid fresh database credential"
        )
        private = root / "private"
        mapped = private / "mapped"
        inv = dict(
            account_directory_file=str(mapped / "directory/accounts.json"),
            managed_runtime_directory=str(mapped / "registry"),
            managed_runtime_resources_directory=str(lanes),
            policy_root=str(mapped / "policy"),
            public_origin=core.PUBLIC,
            postgres_admin_dsn=(
                f"host=127.0.0.1 port={db['loopback_port']} "
                f"dbname=postgres user=postgres password={secret}"
            ),
            nats_image=docker("image", "inspect", "--format", "{{.Id}}", core.NATS),
            approved_model_base_urls=site["model_bases"],
            recording=settings,
            nats_docker_mode="octopus-rootless",
            storage_socket_root=str(private / "storage-sockets"),
            api_host_uid=110000,
        )
        held = core.read_private(host / "assembly.json")
        core.require(held["trusted_network_no_docker"] is False, "expected held assembly")
        # Full API identity+UID maps, file/mount pins and config checked using genuine inventory.
        inspect = """from provision_accounts import HostInventory
from octopus_mapped_runtime import BindingConfig,ApiView
h=Path(sys.argv[2]); inv=HostInventory.model_validate(json.load(sys.stdin))
b=BindingConfig.model_validate_json((h/'binding.json').read_bytes())
ApiView(inv,b,h/'assembly.json').preflight_no_network()
"""
        frozen(inspect, host, data=json.dumps(inv))
        core.write_new(host / "activation.intent", {"version": 1, "scope": "account-only"})
        core.write_new(host / "admitted-assembly.json", held | {"trusted_network_no_docker": True})
        core.write_new(host / "account-only.json", dict(version=1, enabled=True, inventory=inv))
        frozen(
            "from fair_slot import FairSlot;FairSlot(Path(sys.argv[2]),()).initialize()",
            host / "slot",
        )
    finally:
        os.close(held_lock)
    argv = json.loads(
        frozen(
            "from fresh_provision_loop import command;"
            "print(json.dumps(command(Path(sys.argv[2]))))",
            host,
        )
    )
    result = json.loads(core.run(argv))
    core.require(result.get("status") == "done", "initial reconcile did not finish")
    with unit.open("x") as f:
        f.write(unit_text)
        f.flush()
        os.fsync(f.fileno())
    ctl("daemon-reload")
    core.require(
        ctl("show", "--property=FragmentPath", "--value", unit_name) == str(unit)
        and not ctl("show", "--property=DropInPaths", "--value", unit_name),
        "unexpected provision service config",
    )
    ctl("enable", "--now", unit_name)
    core.require(ctl("is-active", unit_name) == "active", "provisioner not active")
    core.write_new(stamp, {"version": 1, "unit": unit_name, "scope": "account-only"})
    return {
        "stage": "account-provisioner-active",
        "account_readiness": "check authenticated account status",
        "recording_dispatch": False,
    }
