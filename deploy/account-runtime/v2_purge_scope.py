"""Read-only fresh-generation PG ownership proof; never create/repair transport."""

import hashlib
import json
import os
import re
import stat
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


_PROJECTION = """import hashlib,os,stat,sys
from pathlib import Path
root=Path('/projection'); path=root/'api.json'
assert os.geteuid()==os.getegid()==10001 and os.statvfs(root).f_flag & os.ST_RDONLY
assert {p.name for p in root.iterdir()}=={'api.json'}
st=root.lstat(); assert stat.S_ISDIR(st.st_mode) and st.st_uid==st.st_gid==10001
assert stat.S_IMODE(st.st_mode)==0o700 and [st.st_dev,st.st_ino]==[int(v) for v in sys.argv[2:]]
fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
with os.fdopen(fd,'rb') as stream:
 s=os.fstat(fd); assert stat.S_ISREG(s.st_mode) and 0<s.st_size<=1048576
 assert s.st_nlink==1 and s.st_uid==s.st_gid==10001 and stat.S_IMODE(s.st_mode)==0o600
 assert hashlib.sha256(stream.read(1048577)).hexdigest()==sys.argv[1]
 after=path.lstat(); assert os.path.samestat(s,after) and s.st_ctime_ns==after.st_ctime_ns
assert os.path.samestat(st,root.lstat()) and {p.name for p in root.iterdir()}=={'api.json'}
"""


def verify_projection(view):
    b = view.binding
    _require(b.lifecycle_profile == "account-purge-earlink-v1" and view.docker_target().fresh)
    spec = view._initial_assembly.select(
        "layout", extra_argv=("purge", "/ear-c32/api-config/api.json")
    )
    (projection,) = (row for row in spec.binds if row.target == "/ear-c32/api-config")
    root = b.resource_root.parent.parent.parent
    path = root / "private/mapped/layout-config"
    _require(
        root.parent == Path.home()
        and path.resolve(strict=True) == path
        and str(path) == projection.source
        and projection.read_only
    )
    projection.pin.check(path.lstat())
    r = view._docker(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--pids-limit=32",
        "--memory=128m",
        "--user=10001:10001",
        "--entrypoint",
        b.api_python,
        "--mount",
        f"type=bind,source={path},target=/projection,readonly",
        b.api_image_id,
        "-IB",
        "-c",
        _PROJECTION,
        b.api_config_sha256,
        str(projection.pin.dev),
        str(projection.pin.ino),
    )
    _require(r.returncode == 0 and not r.stdout)
    projection.pin.check(path.lstat())


def verify_genesis(view):
    """Idle activation may precede the UI grant. It never consumes a ticket."""
    binding = view.binding
    _require(
        binding.lifecycle_profile in ("account-purge-v1", "account-purge-earlink-v1")
        and view.docker_target().fresh
    )
    view()
    if binding.lifecycle_profile == "account-purge-earlink-v1":
        verify_projection(view)
    r = view._docker(
        "exec",
        "--user",
        "10001:10001",
        binding.api_container_id,
        binding.api_python,
        "-IB",
        "-c",
        "import json;from ear_api.device_never import genesis;"
        "obj=json.loads(genesis(admitted=False));"
        "assert obj['profile']==__import__('sys').argv[1]; print(obj['generation'])",
        binding.lifecycle_profile,
    )
    _require(
        r.returncode == 0
        and r.stdout
        == (getattr(binding, "device_purge_generation", None) or binding.device_never_generation)
        + "\n"
    )
    view()


def database_cluster(view, inventory):
    """Tie every SQL cleanup connection to the deployed PG container and its cluster ID."""
    b = view.binding
    target = view.docker_target()
    _require(
        target.fresh
        and b.version == 2
        and b.lifecycle_profile in ("account-purge-v1", "account-purge-earlink-v1")
    )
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


def worker_scope(view):
    """Read-only attestation around a cleanup RPC. Never start or repair a stopped endpoint."""
    b = view.binding
    _require(
        b.lifecycle_profile == "account-purge-earlink-v1"
        and b.version == 2
        and view.docker_target().fresh
    )
    root = b.resource_root.parent.parent.parent
    _require(
        root == root.resolve(strict=True)
        and root.parent == Path.home()
        and b.resource_root == root / "private/mapped/resources"
    )
    host = root / "host"
    pin = read_document(host / "device-worker.json")
    if pin is None:
        raise UnknownOutcome("missing managed device-worker binding")
    _require(
        type(pin) is dict
        and set(pin) == {"id", "image", "network", "generation", "name", "mount_pins"}
    )
    _require(
        re.fullmatch("[a-f0-9]{64}", pin["id"])
        and re.fullmatch("sha256:[a-f0-9]{64}", pin["image"])
        and re.fullmatch("[a-f0-9]{64}", pin["network"])
    )
    name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    _require(pin["generation"] == name and pin["name"] == name + "-device-" + pin["image"][7:23])
    _require(read_document(host / "device-images" / (pin["image"][7:] + ".json")) == pin)
    # Do not project Env, arguments supplied by clients, or other container output to logs.
    fields = (
        ".Id",
        ".Image",
        ".Name",
        ".Path",
        ".Args",
        ".Config.User",
        ".Config.Labels",
        ".HostConfig.NetworkMode",
        ".HostConfig.Privileged",
        ".HostConfig.ReadonlyRootfs",
        ".HostConfig.CapDrop",
        ".HostConfig.CapAdd",
        ".HostConfig.PortBindings",
        ".HostConfig.PublishAllPorts",
        ".HostConfig.Devices",
        ".HostConfig.GroupAdd",
        ".HostConfig.SecurityOpt",
        ".NetworkSettings.Networks",
        ".Mounts",
        ".State.Running",
        ".State.StartedAt",
        ".State.Paused",
        ".State.Restarting",
        ".State.Dead",
        ".HostConfig.PidMode",
    )
    result = view._docker(
        "inspect",
        "--type=container",
        "--format",
        "\n".join("{{json " + f + "}}" for f in fields),
        pin["id"],
    )
    _require(result.returncode == 0 and len(result.stdout) <= 16384)
    v = dict(zip(fields, (json.loads(r) for r in result.stdout.splitlines()), strict=True))
    _require(
        v[".Id"] == pin["id"]
        and v[".Image"] == pin["image"]
        and v[".Name"] == "/" + pin["name"]
        and v[".Path"] == "/app/.venv/bin/python"
        and v[".Args"]
        == ["-I", "-B", "-m", "ear_device_exchange.worker", "/exchange/config/worker.json"]
        and v[".Config.User"] == "10001:10001"
        and v[".Config.Labels"].get("ear.device.generation") == name
    )
    _require(
        v[".State.Running"] is True
        and not any(
            v[k]
            for k in (
                ".State.Paused",
                ".State.Restarting",
                ".State.Dead",
                ".HostConfig.Privileged",
                ".HostConfig.CapAdd",
                ".HostConfig.PortBindings",
                ".HostConfig.PublishAllPorts",
                ".HostConfig.Devices",
                ".HostConfig.GroupAdd",
                ".HostConfig.PidMode",
            )
        )
        and v[".HostConfig.SecurityOpt"] == ["no-new-privileges:true"]
        and v[".HostConfig.ReadonlyRootfs"] is True
        and v[".HostConfig.CapDrop"] == ["ALL"]
    )
    net = v[".NetworkSettings.Networks"]
    _require(
        v[".HostConfig.NetworkMode"] in (name + "-device", pin["network"])
        and len(net) == 1
        and set(net) <= {name + "-device", pin["network"]}
        and next(iter(net.values()))["NetworkID"] == pin["network"]
    )
    area = root / "private/device-exchange"
    primary = root / "private/mapped"
    wanted = {
        "/exchange/" + k: (p, rw)
        for k, p, rw in [
            ("config", area / "config", False),
            ("state", area / "state", True),
            ("materials", area / "materials", True),
            ("rpc", primary / "device-rpc", True),
            ("directory", primary / "directory", False),
        ]
    }
    mounts = v[".Mounts"]
    _require(len(mounts) == len(wanted) and set(pin["mount_pins"]) == set(wanted))
    _require({m["Destination"] for m in mounts} == set(wanted))
    for m in mounts:
        dst = m["Destination"]
        path, rw = wanted[dst]
        st = path.lstat()
        _require(
            path.resolve(strict=True) == path
            and stat.S_ISDIR(st.st_mode)
            and (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (110000, 110000, 0o700)
            and m["Type"] == "bind"
            and m["Source"] == str(path)
            and m["RW"] is rw
            and m["Propagation"] == "rprivate"
            and pin["mount_pins"][dst] == [st.st_dev, st.st_ino]
        )
    return pin["id"], v[".State.StartedAt"]
