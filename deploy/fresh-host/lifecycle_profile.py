"""Admit only a new, explicitly device-free generation. Never edit an old binding or unit."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

PROFILE = "account-purge-v1"
MANAGED = "account-purge-earlink-v1"


def device_free_site(site):
    # Canonical original receipt: absence, not "worker currently stopped".
    return site.get("lifecycle_profile") == PROFILE and not {
        "device_exchange",
        "device_worker_image",
    }.intersection(site)


def verify_genesis(root, docker, core, identity, *, admitted=False):
    # The same code the API will execute: live read-only config, identical private
    # twin, directory inode, no device configuration, and optionally the final seal.
    code = (
        "import sys,json;from ear_api.device_never import genesis;"
        "print(json.loads(genesis(admitted=sys.argv[1]=='1'))['generation'])"
    )
    generation = docker(
        "exec", "--user=10001:10001", identity, core.PY, "-IB", "-c", code, str(int(admitted))
    )
    core.require(re.fullmatch("[0-9a-f]{64}", generation), "missing fresh device-free genesis")
    return generation


def descriptors(root, name):
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(root)):
        raise ValueError("unsafe systemd argument path")
    rel = root / "mapped-release"
    host = root / "host"
    service = name + "-purge.service"
    timer = name + "-purge.timer"
    argv = [
        rel / "rootfs/usr/bin/python3",
        "-E",
        "-s",
        "-B",
        rel / "source/deploy/account-runtime/octopus_mapped_runtime.py",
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
    # Same trusted UID/user manager as provisioning. Direct MainPID (no shell/loop).
    return {
        service: "[Unit]\nDescription=Ear confirmed account purge (one ticket)\n"
        "[Service]\nType=oneshot\nUMask=0077\nRestart=no\nTimeoutStartSec=infinity\n"
        "TimeoutStopSec=infinity\nKillMode=process\nSendSIGKILL=no\nSuccessExitStatus=75\n"
        + "ExecStart="
        + " ".join(map(str, argv))
        + "\n",
        timer: "[Unit]\nDescription=Check for a confirmed Ear account deletion\n"
        "[Timer]\nOnActiveSec=15s\nOnUnitInactiveSec=15s\nAccuracySec=1s\nPersistent=false\n"
        f"Unit={service}\n[Install]\nWantedBy=timers.target\n",
    }


def _unit_file(path, text, core):
    if not os.path.lexists(path):
        with path.open("x") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        d = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    s = path.lstat()
    core.require(
        stat.S_ISREG(s.st_mode)
        and s.st_nlink == 1
        and s.st_uid == os.getuid()
        and not s.st_mode & 0o022
        and path.read_text() == text,
        "unexpected purge unit: refusing to replace",
    )


def _pins(root, binding, info, core):
    dirs = {
        "directory",
        "registry",
        "resources",
        "api-run",
        "api-config",
        "policy",
        "storage-sockets",
    }
    if binding.get("lifecycle_profile") == MANAGED:
        dirs.add("device-rpc")
    rows = binding["api_binds"]
    actual = info["Mounts"]
    core.require(
        len(rows) == len(actual) == len(dirs)
        and {r["target"] for r in rows}
        == {m["Destination"] for m in actual}
        == {"/ear-c32/" + n for n in dirs},
        "unexpected API mounts",
    )
    for row in rows:
        name = row["target"].removeprefix("/ear-c32/")
        src = (
            root
            / "private"
            / ("storage-sockets" if name == "storage-sockets" else "mapped/" + name)
        )
        m = next(item for item in actual if item["Destination"] == row["target"])
        s = src.stat()
        ro = name in {"api-config", "storage-sockets", "device-rpc"}
        core.require(
            src == src.resolve(strict=True)
            and stat.S_ISDIR(s.st_mode)
            and (s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode)
            == tuple(row[k] for k in ("device", "inode", "uid", "gid", "mode"))
            and row["source"] == m["Source"] == str(src)
            and row["read_only"] is ro
            and m["RW"] is (not ro)
            and m["Type"] == "bind",
            "API bind identity changed",
        )


# Run only in a one-shot helper with the exact pinned directory and config RO,
# plus a writable alias for that same config directory. Publish with no replace.
_PUBLISH = """import ctypes,os,sys,json,tempfile
from pathlib import Path
from ear_api.device_never import CONFIG, ACTIVE, genesis
raw = genesis(admitted=False)
if json.loads(raw)['generation'] != sys.argv[1]: raise ValueError
p = Path(sys.argv[2])
if not os.path.samefile(CONFIG, p): raise ValueError
fd=os.open(p,os.O_DIRECTORY|os.O_NOFOLLOW)
try:
 if not os.path.lexists(p/ACTIVE):
  with tempfile.NamedTemporaryFile(dir=p,delete=False) as f:
   os.fchmod(f.fileno(),0o400); f.write(raw); f.flush(); os.fsync(f.fileno())
  # No transient second link: after a crash the active seal is either absent or complete.
  libc=ctypes.CDLL(None,use_errno=True)
  if libc.renameat2(fd,os.fsencode(Path(f.name).name),fd,os.fsencode(ACTIVE),1):
   raise OSError(ctypes.get_errno(), 'exclusive admission failed')
 os.fsync(fd)
 if genesis(admitted=True) != raw: raise ValueError
finally: os.close(fd)
"""


def activate_purge(root, receipt, docker, core):
    from offline_execution_lock import acquire_fresh_lock, fresh_lock_fields

    host = root / "host"
    site = receipt["site"]
    name = site["name"]
    binding = core.read_private(host / "binding.json")
    container, image = receipt["containers"]["api"]
    profile = site.get("lifecycle_profile")
    managed = profile == MANAGED
    core.require(
        (device_free_site(site) or (managed and site.get("device_exchange") is True))
        and binding.get("lifecycle_profile") == profile
        and binding["version"] == 2
        and binding["installation_mode"] == "fresh"
        and name == "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
        and root == root.resolve(strict=True)
        and root.parent == Path.home()
        and fresh_lock_fields(host, binding) == receipt["lock"]
        and binding["api_container_id"] == container
        and binding["api_image_id"] == image
        and binding["fresh_docker"] == receipt["docker"]["target"],
        "purge profile is not the installed fresh generation",
    )
    generation = binding["device_purge_generation" if managed else "device_never_generation"]
    paths = descriptors(root, name)
    service, timer = paths
    folder = Path.home() / ".config/systemd/user"
    core.require(folder == folder.resolve(strict=True), "noncanonical unit directory")

    def live():
        if managed:
            # A stopped but attested module is still installed. Do not start it, and
            # never activate purge against an absent/unpinned manager or worker.
            from device_install import verify

            verify(docker, root, receipt, core)
        core.check_live(
            docker, name + "-api", container, image, name, profile, root if managed else None
        )
        info = json.loads(docker("inspect", "--type=container", container))[0]
        _pins(root, binding, info, core)
        core.require(
            verify_genesis(root, docker, core, container) == generation, "device-free genesis drift"
        )

    live()
    intent = host / "purge-service.intent"
    stamp = host / "purge-service.json"
    record = dict(
        version=1,
        profile=profile,
        generation=generation,
        api=container,
        units={k: hashlib.sha256(v.encode()).hexdigest() for k, v in paths.items()},
    )

    def ctl(*args):
        return core.run(["/usr/bin/systemctl", "--user", *args])

    def prop(unit, key):
        return ctl("show", "--property=" + key, "--value", unit)

    def verify_units():
        for u in paths:
            core.require(
                prop(u, "LoadState") == "loaded"
                and prop(u, "FragmentPath") == str(folder / u)
                and not prop(u, "DropInPaths")
                and prop(u, "NeedDaemonReload") == "no",
                "unverified loaded purge descriptor",
            )

    def timer_active():
        core.require(
            ctl("is-active", timer) == "active"
            and ctl("is-enabled", timer) == "enabled"
            and prop(timer, "Triggers") == service,
            "purge timer not enabled for exact service",
        )

    if not os.path.lexists(intent):
        core.require(
            not os.path.lexists(stamp)
            and all(not os.path.lexists(folder / u) and core.user_unit_absent(u) for u in paths),
            "occupied purge activation path",
        )
        core.write_new(intent, record)
    core.require(core.read_private(intent) == record, "purge activation intent changed")
    published = docker(
        "exec",
        "--user=10001:10001",
        container,
        core.PY,
        "-IB",
        "-c",
        "import os; print(int(os.path.lexists('/ear-c32/api-config/purge-admitted.json')))",
    )
    core.require(published in ("0", "1"), "unknown admission state")
    done = os.path.lexists(stamp)
    core.require(not done or published == "1", "missing original final admission")
    if done:
        core.require(core.read_private(stamp) == record, "purge activation receipt drift")
    if published == "1":
        core.require(
            all(os.path.lexists(folder / u) for u in paths)
            and verify_genesis(root, docker, core, container, admitted=True) == generation,
            "partial or unknown published admission",
        )
    for unit, text in paths.items():
        _unit_file(folder / unit, text, core)
    if published == "0":
        ctl("daemon-reload")
    verify_units()
    if published == "0":
        # The active timer references the oneshot so systemd does not unload its
        # exit status between start and readback. Still no Web admission here.
        ctl("enable", "--now", timer)
        timer_active()
        ctl("start", service)
        core.require(
            prop(service, "Result") == "success"
            and prop(service, "ExecMainCode") == "1"
            and prop(service, "ExecMainStatus") == "0",
            "purge one-shot did not finish",
        )
    timer_active()
    if published == "0":
        fd = acquire_fresh_lock(host, receipt["lock"])
        if fd is None:
            raise ValueError("generation busy; no purge admission published by this invocation")
        try:
            live()
            verify_units()
            timer_active()
            cfg = root / "private/mapped/api-config"
            directory = root / "private/mapped/directory"
            docker(
                "run",
                "--rm",
                "--pull=never",
                *core.BASE,
                "--user=10001:10001",
                "--env=EAR_API_LIFECYCLE_PROFILE=" + profile,
                *(["--env=" + e for e in core._MODULE_ENV] if managed else []),
                "--env=EAR_API_ACCOUNT_PURGE=1",
                "--entrypoint",
                core.PY,
                *core.mount(cfg, "/ear-c32/api-config", True),
                *core.mount(directory, "/ear-c32/directory", True),
                *core.mount(cfg, "/admission"),
                image,
                "-IB",
                "-c",
                _PUBLISH,
                generation,
                "/admission",
            )
            core.require(
                verify_genesis(root, docker, core, container, admitted=True) == generation,
                "purge seal readback failed",
            )
        finally:
            os.close(fd)
    core.require(
        verify_genesis(root, docker, core, container, admitted=True) == generation,
        "purge seal missing",
    )
    if not done:
        # Verify the actual authenticated DTO, not merely the file we published.
        mapped = root / "private/mapped"
        code = """import httpx,json
from pathlib import Path
transport=httpx.HTTPTransport(uds='/api/api.sock')
key=json.loads(Path('/bootstrap/owner.json').read_bytes())['credential']
with httpx.Client(transport=transport,base_url='http://127.0.0.1:18186',trust_env=False) as client:
 headers={'Authorization':'Bearer '+key}
 r=client.get('/v1/settings/accounts',headers=headers)
 if r.status_code!=200 or r.json().get('purge_enabled') is not True: raise ValueError
"""
        docker(
            "run",
            "--rm",
            "--pull=never",
            *core.BASE,
            "--user=10001:10001",
            "--entrypoint",
            core.PY,
            *core.mount(mapped / "api-run", "/api", True),
            *core.mount(mapped / "bootstrap", "/bootstrap", True),
            image,
            "-IB",
            "-c",
            code,
        )
        core.write_new(stamp, record)
    return "admitted-device-worker" if managed else "admitted-device-free"
