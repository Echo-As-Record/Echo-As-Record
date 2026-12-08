"""Read-only fresh-generation PG ownership proof; never create/repair transport."""

import hashlib
import os
from pathlib import Path

import provision_local as local
from provision_accounts import UnknownOutcome, read_document
from psycopg.conninfo import conninfo_to_dict


def _require(ok):
    if not ok:
        raise UnknownOutcome("fresh database installation binding not proven")


def verify_main_argv(root, actual):
    """The only destructive v2 CLI is the direct, pinned generation executable."""
    release = root / "mapped-release"
    host = root / "host"
    expect = [
        release / "rootfs/usr/bin/python3",
        "-E",
        "-s",
        "-B",
        release / "source/deploy/account-runtime/octopus_mapped_runtime.py",
        "--mapped",
        "--installation-mode",
        "fresh",
        "--provision-only",
        "--once",
        "--account-purge",
        "--config",
        host / "account-only.json",
        "--assembly",
        host / "admitted-assembly.json",
        "--binding",
        host / "binding.json",
        "--slot-directory",
        host / "slot",
    ]
    _require(root.resolve(strict=True) == root and root.parent == Path.home())
    _require(actual == b"\x00".join(os.fsencode(arg) for arg in expect) + b"\x00")


def verify_genesis(view):
    """Idle activation may precede the UI grant. It never consumes a ticket."""
    binding = view.binding
    _require(binding.lifecycle_profile == "account-purge-v1" and view.docker_target().fresh)
    view()
    r = view._docker(
        "exec",
        "--user",
        "10001:10001",
        binding.api_container_id,
        binding.api_python,
        "-IB",
        "-c",
        "import json;from ear_api.device_never import genesis;"
        "print(json.loads(genesis(admitted=False))['generation'])",
    )
    _require(r.returncode == 0 and r.stdout == binding.device_never_generation + "\n")
    view()


def database_cluster(view, inventory):
    """Tie every SQL cleanup connection to the deployed PG container and its cluster ID."""
    b = view.binding
    target = view.docker_target()
    _require(target.fresh and b.version == 2 and b.lifecycle_profile == "account-purge-v1")
    host = inventory.managed_runtime_resources_directory.parent
    site = host.parent
    _require(host.name == "host" and site.resolve(strict=True) == site)
    installed = read_document(site / "installed.json")
    transport = read_document(host / "pg-transport.json")
    if installed is None or transport is None:
        raise UnknownOutcome("missing fresh database binding")
    _require(installed["docker"]["target"] == b.fresh_docker.model_dump(mode="json"))
    _require(installed["containers"]["api"] == [b.api_container_id, b.api_image_id])
    cid, image = installed["containers"]["pg"]
    _require(local._resource_id(cid) == cid)
    opts = conninfo_to_dict(local.admin_dsn(inventory))
    port = opts.get("port")
    _require(
        isinstance(port, str)
        and opts["user"] == "postgres"
        and transport == {"version": 1, "port": int(port), "pg": cid}
    )

    def docker(*args):
        r = local._docker(*args, target=target)
        _require(r.returncode == 0 and len(r.stdout) <= 4096)
        return r.stdout.strip()

    name = "ear-" + hashlib.sha256(os.fsencode(site)).hexdigest()[:12]
    format_ = (
        "{{.Id}} {{.Image}} {{.State.Running}} {{.HostConfig.NetworkMode}} "
        '{{index .Config.Labels "ear.fresh.generation"}}'
    )
    _require(
        installed["site"]["name"] == name
        and docker("inspect", "--type=container", "--format", format_, cid)
        == f"{cid} {image} true none {name}"
    )
    # Local query *inside* the fixed container; DSN/secret never leave Docker.
    # FreshDatabase compares the number on every actual loopback connection.
    cluster = docker(
        "exec",
        cid,
        "sh",
        "-ec",
        'export PGPASSWORD="$(cat /run/pg-password)"; exec psql -w -XAt -U postgres -c "$1"',
        "sh",
        "SELECT system_identifier::text FROM pg_control_system()",
    )
    _require(cluster.isascii() and cluster.isdigit() and len(cluster) <= 20)
    return cluster
