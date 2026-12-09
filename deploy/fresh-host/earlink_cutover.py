"""Forward-only, fenced cutover primitives. No snapshots of business files or credentials."""

import hashlib
import json
import os
import re
import secrets
import stat
from pathlib import Path

import container_setup
import device_install
import device_runtime as rt
import install as core
import lifecycle_profile as life
import release
import runtime_files
from ui_release import fsync_dir

SCRIPTS = frozenset(
    {
        "octopus_mapped_runtime.py",
        "mapped_cleanup_services.py",
        "v2_purge_scope.py",
        "account_purge_dispatch.py",
    }
)


def need(ok):
    core.require(ok, "EarLink migration evidence changed; keep maintenance fences closed")


def digest(b):
    return hashlib.sha256(b).hexdigest()


def blob(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False).encode()


def read(path, mode):
    s = path.lstat()
    need(
        path == path.resolve(strict=True)
        and stat.S_ISREG(s.st_mode)
        and s.st_nlink == 1
        and s.st_uid == os.getuid()
        and stat.S_IMODE(s.st_mode) == mode
    )
    return path.read_bytes()


def publish(path, data, *, mode=0o600, before=None, scratch=None):
    """CAS on exact reviewed bytes (or absence); crash after rename/link is replayable."""
    need(path.parent == path.parent.resolve(strict=True))
    if os.path.lexists(path):
        old = read(path, mode)
        if old == data:
            fsync_dir(path.parent)
            return
        need(before is not None and digest(old) == before)
    else:
        need(before is None)
    scratch = path.parent if scratch is None else scratch
    need(scratch.stat().st_dev == path.parent.stat().st_dev)
    tmp = scratch / (".earlink-stage-" + secrets.token_hex(16))
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fchmod(f.fileno(), mode)
        os.fsync(f.fileno())
    if before is None:
        # renameat2(RENAME_NOREPLACE), no transient second link at the destination
        rename_new(tmp, path)
    else:
        need(digest(read(path, mode)) == before)
        os.replace(tmp, path)
        fsync_dir(scratch)
    fsync_dir(path.parent)


def rename_new(source, dest):
    import ctypes

    need(source == source.resolve(strict=True) and dest.parent == dest.parent.resolve(strict=True))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(dest), 1):
        raise OSError(ctypes.get_errno(), "exclusive migration rename failed")
    fsync_dir(dest.parent)
    fsync_dir(source.parent)


def planned_scripts(root, sha):
    """Old sealed rootfs (including account helpers and network pins) stays immutable."""
    rel = root / "mapped-release"
    seal = read(rel / "sealed.json", 0o600)
    need(digest(seal) == sha)
    obj = json.loads(seal)
    manifest = rel / "rootfs.manifest.json"
    need(release.digest(manifest) == obj["manifest"])
    release.verify_tree(rel / "rootfs", json.loads(manifest.read_bytes())["files"])
    scripts = release.scripts(core.REPO)
    destdir = rel / "source/deploy/account-runtime"
    need(destdir.stat().st_dev == (root / "host").stat().st_dev)
    expected = {p.name for p in scripts}
    need({p.name for p in destdir.iterdir()} == expected)
    old = obj["host_scripts"]
    new = release.signature(core.REPO)
    # uv/pyproject hashes attest the old rootfs build, not the new API. Never repin those.
    need(old.keys() == new.keys())
    targets = old.copy()
    for p in scripts:
        key = str(p.relative_to(core.REPO))
        need(digest(read(destdir / p.name, 0o444)) == old[key])
        if p.name in SCRIPTS:
            targets[key] = new[key]
        else:
            need(old[key] == new[key])
    return {"original": obj, "sha": sha, "targets": targets}


def apply_scripts(root, record):
    rel = root / "mapped-release"
    original = record["original"]
    targets = record["targets"]
    need(original["host_scripts"].keys() == targets.keys())
    for p in release.scripts(core.REPO):
        key = str(p.relative_to(core.REPO))
        old = original["host_scripts"][key]
        dst = rel / "source" / key
        if p.name in SCRIPTS:
            raw = p.read_bytes()
            need(digest(raw) == targets[key])
            publish(dst, raw, mode=0o444, before=old, scratch=root / "host")
        else:
            need(digest(read(dst, 0o444)) == old == targets[key] == release.digest(p))
    publish(rel / "sealed.json", blob(original | {"host_scripts": targets}), before=record["sha"])


def verify_release(root, wal):
    record = wal["scripts"]
    rel = root / "mapped-release"
    seal = json.loads(read(rel / "sealed.json", 0o600))
    need(seal == (record["original"] | {"host_scripts": record["targets"]}))
    manifest = rel / "rootfs.manifest.json"
    need(release.digest(manifest) == seal["manifest"])
    release.verify_tree(rel / "rootfs", json.loads(manifest.read_bytes())["files"])
    dest = rel / "source/deploy/account-runtime"
    scripts = release.scripts(core.REPO)
    need({p.name for p in dest.iterdir()} == {p.name for p in scripts})
    for p in scripts:
        need(
            release.digest(p)
            == digest(read(dest / p.name, 0o444))
            == record["targets"][str(p.relative_to(core.REPO))]
        )


# Mount only newly created directories. Neither the live parents nor their children
# (accounts, API sockets, PG files) are reachable by the namespace-root stage writer.
_STAGE_DIRS = ("device-exchange", "mapped/device-rpc", "mapped/layout-config")
_API_OWNER = 110000  # Required rootless mapping: container UID/GID 10001.
_STAGE = """import os,sys,json,importlib.util
from pathlib import Path
os.umask(0o077)
s=importlib.util.spec_from_file_location("ear_setup", "/setup.py")
m=importlib.util.module_from_spec(s);s.loader.exec_module(m)
r=Path('/new'); c=json.load(sys.stdin)
m.setup_device(r,c['server']['external_https_origin'],sys.argv[1],c,stage_only=True)
def failed(e): raise e
for name in ('device-exchange','mapped/device-rpc','mapped/layout-config'):
 for root,dirs,files in os.walk(r/name,topdown=False,onerror=failed):
  fd=os.open(root, os.O_DIRECTORY|os.O_NOFOLLOW);os.fsync(fd);os.close(fd)
"""


def statpin(p):
    s = p.lstat()
    need(stat.S_ISDIR(s.st_mode) and p == p.resolve(strict=True))
    return [s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode]


def _siblings(root, generation):
    need(isinstance(generation, str) and re.fullmatch("[a-f0-9]{64}", generation))
    result = {}
    for name in _STAGE_DIRS:
        dest = root / "private" / name
        need(statpin(dest.parent)[2:] == [os.getuid(), os.getgid(), stat.S_IFDIR | 0o700])
        result[name] = (dest.with_name(f".earlink-stage-{generation}-{dest.name}"), dest)
    return result


def check_staged(root, rec, generation):
    # Reject a legacy/nested-scratch WAL before stopping the old API or migrating markers.
    # Recover only inodes from this transaction, at exactly one of the two derived paths.
    need(
        isinstance(rec, dict)
        and set(rec) == {"version", "generation", "dirs"}
        and rec["version"] == 2
        and rec["generation"] == generation
        and isinstance(rec["dirs"], dict)
        and set(rec["dirs"]) == set(_STAGE_DIRS)
    )
    paths = _siblings(root, generation)
    for name, (source, dest) in paths.items():
        need(os.path.lexists(source) != os.path.lexists(dest))
        pin = statpin(source if os.path.lexists(source) else dest)
        owner = (
            (os.getuid(), os.getgid()) if name == "device-exchange" else (_API_OWNER, _API_OWNER)
        )
        need(pin == rec["dirs"][name] and pin[2:] == [*owner, stat.S_IFDIR | 0o700])
    return paths


def stage(root, d, image, generation, cfg):
    # mkdir without exist_ok (exclusive); never adopt unknown contents, even after a crash.
    paths = _siblings(root, generation)
    need(all(not os.path.lexists(p) for pair in paths.values() for p in pair))
    inodes = {}
    for name, (source, _) in paths.items():
        source.mkdir(mode=0o700)
        pin = statpin(source)
        need(
            pin[2:] == [os.getuid(), os.getgid(), stat.S_IFDIR | 0o700]
            and not any(source.iterdir())
        )
        inodes[name] = pin[:2]
        fsync_dir(source.parent)
    d(
        "run",
        "--rm",
        "--pull=never",
        "-i",
        *core.BASE,
        "--user=0:0",
        "--cap-add=CHOWN",
        "--cap-add=DAC_OVERRIDE",
        "--entrypoint",
        core.PY,
        *(arg for name, (source, _) in paths.items() for arg in core.mount(source, "/new/" + name)),
        *core.mount(Path(container_setup.__file__).resolve(), "/setup.py", True),
        image,
        "-IB",
        "-c",
        _STAGE,
        generation,
        data=json.dumps(cfg),
    )
    pins = {name: statpin(source) for name, (source, _) in paths.items()}
    need(all(pins[name][:2] == before for name, before in inodes.items()))
    rec = {"version": 2, "generation": generation, "dirs": pins}
    check_staged(root, rec, generation)
    return rec


_CLIENT = """import os,sys,json,stat,tempfile
from pathlib import Path
os.umask(0o077)
c=json.loads(Path('/worker/worker.json').read_bytes());p=Path('/cfg/device-socket.json')
data=json.dumps({'bearer':c['bearer'],'socket_path':'/ear-c32/device-rpc/worker.sock'},sort_keys=True).encode()
def sync(p):
 f=os.open(p,os.O_DIRECTORY|os.O_NOFOLLOW);os.fsync(f);os.close(f)
if not os.path.lexists(p):
 with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
  f.write(data);f.flush();os.fchmod(f.fileno(),0o600);os.fsync(f.fileno())
 os.rename(f.name,p)
s=p.lstat()
if not(stat.S_ISREG(s.st_mode) and s.st_uid==os.geteuid() and s.st_nlink==1
       and stat.S_IMODE(s.st_mode)==0o600 and p.read_bytes()==data): raise ValueError
sync(p.parent)
m=Path('/run-api/device-module');m.mkdir(mode=0o700,exist_ok=True);s=m.lstat()
if not(stat.S_ISDIR(s.st_mode) and s.st_uid==os.geteuid()
       and stat.S_IMODE(s.st_mode)==0o700 and not any(m.iterdir())):raise ValueError
sync(m.parent)
"""


def publish_dirs(root, d, rec, image):
    paths = check_staged(root, rec, rec["generation"])
    private = root / "private"
    mapped = private / "mapped"
    for name, (source, dest) in paths.items():
        if os.path.lexists(dest):
            need(not os.path.lexists(source) and statpin(dest) == rec["dirs"][name])
            fsync_dir(dest.parent)
        else:
            need(statpin(source) == rec["dirs"][name])
            rename_new(source, dest)
            need(statpin(dest) == rec["dirs"][name])
    d(
        "run",
        "--rm",
        "--pull=never",
        *core.BASE,
        "--user=10001:10001",
        "--entrypoint",
        core.PY,
        *core.mount(private / "device-exchange/config", "/worker", True),
        *core.mount(mapped / "api-config", "/cfg"),
        *core.mount(mapped / "api-run", "/run-api"),
        image,
        "-IB",
        "-c",
        _CLIENT,
    )


def migrate_markers(root, d, image, old, new):
    mapped = root / "private/mapped"
    d(
        "run",
        "--rm",
        "--pull=never",
        *core.BASE,
        "--user=10001:10001",
        "--entrypoint",
        core.PY,
        *core.mount(mapped / "api-config", "/cfg"),
        *core.mount(mapped / "directory", "/directory"),
        image,
        "-IB",
        "-c",
        "from ear_api.device_never import migrate;import sys;from pathlib import Path;"
        "migrate(Path('/cfg'),Path('/directory'),old_generation=sys.argv[1],"
        "new_generation=sys.argv[2])",
        old,
        new,
    )


def create_api(d, root, name, image, oom, generation):
    need(type(oom) is int and 0 <= oom <= 1000)
    mapped = root / "private/mapped"
    return d(
        "create",
        "--pull=never",
        *core.BASE,
        "--memory=512m",
        f"--oom-score-adj={oom}",
        "--restart=no",
        "--label=ear.fresh.generation=" + name,
        "--label=ear.migration=" + generation,
        "--name",
        name + "-api-earlink-" + generation[:16],
        "--user=10001:10001",
        "--env=EAR_API_ACCOUNT_PURGE=1",
        "--env=EAR_API_LIFECYCLE_PROFILE=" + life.MANAGED,
        *("--env=" + e for e in core._MODULE_ENV),
        "--entrypoint",
        core.PY,
        *[a for n in core.DIRS for a in core.mount(mapped / n, "/ear-c32/" + n, n == "api-config")],
        *core.mount(mapped / "device-rpc", "/ear-c32/device-rpc", True),
        *core.mount(root / "private/storage-sockets", "/ear-c32/storage-sockets", True),
        "--health-cmd=" + core.HC,
        "--health-interval=3s",
        image,
        "-I",
        "-B",
        "-c",
        core.SERVE,
        "serve-multiuser",
        "--config",
        core.API_CONFIG,
    )


def bind_new(root, old, cid, generation):
    """Rebind the API pair, profile, RO RPC mount and credential-free helper projection."""
    rec, b, asm = old["receipt"], old["binding"], old["assembly"]
    need(
        b["lifecycle_profile"] == life.PROFILE
        and rec["site"]["lifecycle_profile"] == life.PROFILE
        and len(b["api_binds"]) == 7
    )
    need(
        not {"device_exchange", "device_worker_image"}.intersection(rec["site"])
        and b["device_never_generation"] == old["old_generation"]
    )
    assembly, binding = runtime_files.derive(
        root,
        core.DIRS,
        core.API_CONFIG,
        b["api_config_sha256"],
        {"Id": cid, "Image": old["api_image"], "Path": b["api_executable"], "Args": b["api_argv"]},
        rec["lock"],
        rec["docker"]["target"],
        device=True,
        generation=generation,
        profile=life.MANAGED,
    )
    oldasm, oldbind = runtime_files.derive(
        root,
        core.DIRS,
        core.API_CONFIG,
        b["api_config_sha256"],
        {
            "Id": b["api_container_id"],
            "Image": b["api_image_id"],
            "Path": b["api_executable"],
            "Args": b["api_argv"],
        },
        rec["lock"],
        rec["docker"]["target"],
        generation=old["old_generation"],
    )
    need(
        oldbind == b
        and oldasm == asm
        and old["admitted"] == asm | {"trusted_network_no_docker": True}
    )
    installed = rec | {
        "site": rec["site"]
        | {
            "lifecycle_profile": life.MANAGED,
            "device_exchange": True,
            "device_worker_image": old["worker_image"],
            "api_image": old["api_image"],
        },
        "containers": rec["containers"] | {"api": [cid, old["api_image"]]},
    }
    return installed, binding, assembly


def manager(root, d, rec, worker_image, tx):
    """Reconcile a stopped transaction-labelled worker without writing a lifecycle intent."""
    site = rec["site"]
    name = site["name"]
    host = root / "host"
    unit, body = device_install.manager_unit(root, name)
    netname = name + "-device"
    wname = name + "-device-" + worker_image[7:23]
    out = d(
        "network", "ls", "--no-trunc", "--filter", "name=^" + netname + "$", "--format", "{{.ID}}"
    )
    if not out:
        out = d(
            "network",
            "create",
            "--driver=bridge",
            "--opt=com.docker.network.bridge.enable_icc=false",
            "--label=ear.device.generation=" + name,
            "--label=ear.migration=" + tx,
            netname,
        )
    need(rt.ID.fullmatch(out))
    n = json.loads(d("network", "inspect", out))[0]
    need(
        n["Name"] == netname
        and n["Id"] == out
        and n["Driver"] == "bridge"
        and n["Labels"] == {"ear.device.generation": name, "ear.migration": tx}
        and n["Options"].get("com.docker.network.bridge.enable_icc") == "false"
        and not n["Containers"]
    )
    existing = d("ps", "-aq", "--no-trunc", "--filter", "name=^/" + wname + "$")
    if not existing:
        pin = device_install.create_worker(d, root, core, name, out, worker_image, transaction=tx)
    else:
        need(rt.ID.fullmatch(existing))
        pin = dict(
            id=existing,
            image=worker_image,
            network=out,
            generation=name,
            name=wname,
            mount_pins=rt.mount_pins(root),
        )
    need(
        d.inspect(pin["id"])["Config"]["Labels"]["ear.migration"] == tx
        and not rt.Worker(d, root, rec["containers"]["api"][0], pin).running()
    )
    for folder in [host / "device-manager", host / "device-images"]:
        folder.mkdir(mode=0o700, exist_ok=True)
        s = folder.lstat()
        need(
            folder == folder.resolve(strict=True)
            and stat.S_IMODE(s.st_mode) == 0o700
            and s.st_uid == os.getuid()
        )
        fsync_dir(folder.parent)
    for src in (
        core.HERE / "device_runtime.py",
        core.REPO / "deploy/account-runtime/fresh_docker_target.py",
    ):
        publish(host / "device-manager" / src.name, src.read_bytes(), mode=0o400)
    publish(host / "device-images" / (worker_image[7:] + ".json"), blob(pin))
    publish(host / "device-worker.json", blob(pin))
    publish(unit, body.encode())
    core.run(["/usr/bin/systemctl", "--user", "daemon-reload"])

    def prop(k):
        return core.run(
            ["/usr/bin/systemctl", "--user", "show", "--property=" + k, "--value", unit.name]
        )

    need(
        prop("FragmentPath") == str(unit)
        and not prop("DropInPaths")
        and prop("NeedDaemonReload") == "no"
    )
    core.run(["/usr/bin/systemctl", "--user", "enable", "--now", unit.name])
    device_install.verify(d, root, rec, core)
