"""Local deployment contracts; no systemd, daemon, host ports or real accounts required."""

import argparse
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
container_setup = importlib.import_module("container_setup")
inst = importlib.import_module("device_install")
rt = importlib.import_module("device_runtime")
core = importlib.import_module("install")
runtime_files = importlib.import_module("runtime_files")

IID = "sha256:" + "a" * 64
NEW = "sha256:" + "c" * 64
OCI = "ghcr.io/example/ear-worker@sha256:" + "b" * 64
CID = "c" * 64
NET = "d" * 64
GEN = "ear-generation"


def site(home, **kw):
    options = dict(
        action="plan",
        state=home / "ear-test",
        external_origin="https://ear.example",
        api_image=None,
        model_base=["https://gateway.example/api"],
        docker_socket=home / "no-socket",
        site=None,
    )
    return argparse.Namespace(**(options | kw))


@pytest.mark.parametrize(
    "selector", [IID, OCI, "registry.example.com/ear/stable-device@sha256:" + "d" * 64]
)
def test_site_image_selects_composition_without_enabling_it(tmp_path, monkeypatch, selector):
    monkeypatch.setenv("HOME", str(tmp_path))
    r = core.main(site(tmp_path, device_worker_image=selector))
    assert (
        r["device_module_packaged"] and not r["device_module_enabled"] and not r["publishes_ports"]
    )
    assert not (tmp_path / "ear-test").exists()


@pytest.mark.parametrize(
    "opts",
    [
        dict(device_exchange=True, external_origin=None),
        dict(device_exchange="false"),
        dict(device_exchange=True, lifecycle_profile="account-purge-v1"),
        dict(device_worker_image=IID, lifecycle_profile="account-purge-v1"),
        dict(earlink_checkout=Path("/fixture"), lifecycle_profile="account-purge-v1"),
        dict(device_exchange=False, device_worker_image=IID),
        dict(device_exchange=False, earlink_checkout=Path("/fixture")),
        dict(device_exchange=False, lifecycle_profile="account-purge-earlink-v1"),
        dict(device_worker_image=IID, earlink_checkout=Path("/fixture")),
        dict(device_worker_image=IID, external_origin=None),
        dict(device_worker_image="ghcr.io/ear:latest"),
        dict(device_worker_image="--privileged"),
        dict(device_worker_image="ghcr.io/ear@sha256:" + "1" * 63),
        dict(device_worker_image="https://user:pw@site.example/app@" + IID),
    ],
)
def test_rejects_unsafe_profile(tmp_path, monkeypatch, opts):
    monkeypatch.setenv("HOME", str(tmp_path))
    a = site(tmp_path, **opts)
    with pytest.raises(ValueError):
        core.main(a)
    assert not a.state.exists()


@pytest.mark.parametrize("profile", [None, "account-purge-v1"])
def test_core_only_requires_explicit_opt_out(tmp_path, monkeypatch, profile):
    monkeypatch.setenv("HOME", str(tmp_path))
    a = site(tmp_path, lifecycle_profile=profile, external_origin=None)
    with pytest.raises(ValueError, match="device_exchange=false"):
        core.main(a)
    a.site = tmp_path / "site.json"
    a.site.write_text(json.dumps({"device_exchange": False}))
    result = core.main(core.load_site(a))
    assert not {"device_exchange", "device_worker_image"}.intersection(result["site"])
    assert not result["device_module_packaged"] and not a.state.exists()


@pytest.mark.parametrize("action", ["bootstrap", "install", "plan"])
@pytest.mark.parametrize("profile", [None, "account-purge-earlink-v1"])
@pytest.mark.parametrize("device", [None, True])
def test_absent_artifact_before_state_or_daemon(tmp_path, monkeypatch, action, profile, device):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(core, "check_operator_socket", lambda *_: pytest.fail("touched daemon"))
    a = site(tmp_path, action=action, device_exchange=device, lifecycle_profile=profile)
    with pytest.raises(ValueError, match="device_worker_image"):
        core.main(a)
    assert not a.state.exists()


@pytest.mark.parametrize("action", ["bootstrap", "install", "plan"])
@pytest.mark.parametrize("kind", ["file", "missing"])
def test_missing_checkout_directory_never_creates_state(tmp_path, monkeypatch, action, kind):
    monkeypatch.setenv("HOME", str(tmp_path))
    source = tmp_path / "sdk"
    if kind == "file":
        source.write_bytes(b"not a checkout")
    a = site(tmp_path, action=action, earlink_checkout=source)
    monkeypatch.setattr(core, "check_operator_socket", lambda *_: pytest.fail("touched daemon"))
    with pytest.raises(ValueError, match="existing directory"):
        core.main(a)
    assert not a.state.exists()


def test_wrong_checkout_pin_rejected_before_creation_or_docker(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(core, "check_operator_socket", lambda *_: pytest.fail("touched daemon"))
    a = site(tmp_path, action="bootstrap", earlink_checkout=tmp_path)
    with pytest.raises(ValueError, match="reviewed EarLink revision"):
        core.main(a)
    assert not a.state.exists()


@pytest.mark.parametrize("profile", [None, "account-purge-earlink-v1"])
def test_checkout_is_only_a_build_input(tmp_path, monkeypatch, profile):
    monkeypatch.setenv("HOME", str(tmp_path))
    a = site(tmp_path, earlink_checkout=tmp_path, lifecycle_profile=profile)
    result = core.main(a)
    assert result["site"]["device_exchange"] and "earlink_checkout" not in result["site"]
    assert result["device_module_packaged"] and not result["device_module_enabled"]
    assert "EarLink device module" in result["creates"] and not a.state.exists()


@pytest.mark.parametrize(
    ("device", "profile", "origin"),
    [
        (False, None, None),
        (False, None, "https://ear.example"),
        (False, "account-purge-v1", None),
        (True, None, "https://ear.example"),
        (True, "account-purge-earlink-v1", "https://ear.example"),
    ],
)
def test_omitted_device_uses_original_receipt_before_genesis_checks(
    tmp_path, monkeypatch, device, profile, origin
):
    monkeypatch.setenv("HOME", str(tmp_path))
    a = site(tmp_path, external_origin=origin, lifecycle_profile=profile, docker="unused")
    a.state.mkdir(mode=0o700)
    installed = core.site_inputs(
        site(
            tmp_path,
            device_exchange=device,
            lifecycle_profile=profile,
            external_origin=origin,
            earlink_checkout=tmp_path if device else None,
        )
    )
    receipt = a.state / "installed.json"
    core.write_new(receipt, {"site": installed, "lock": {"synthetic": True}})
    original = receipt.read_bytes()
    assert not hasattr(a, "device_exchange") and not hasattr(a, "earlink_checkout")
    plan = core.main(a)
    assert plan["site"] == installed and plan["creates"] == []
    assert plan["device_module_packaged"] is device
    assert plan["device_module_enabled"] is (None if device else False)

    class ReachedLockCheck(Exception):
        pass

    def check(host, lock):
        assert host == a.state / "host" and lock == {"synthetic": True}
        raise ReachedLockCheck

    locks = importlib.import_module("offline_execution_lock")
    monkeypatch.setattr(locks, "fresh_lock_fields", check)
    monkeypatch.setattr(core, "check_operator_socket", lambda *_: None)
    monkeypatch.setattr(core.os, "umask", lambda *_: None)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    for action in ("bootstrap", "install", "verify", "prepare-runtime", "enable-accounts"):
        a.action = action
        with pytest.raises(ReachedLockCheck):
            core.main(a)
    a.device_exchange = not device
    with pytest.raises(ValueError):
        core.main(a)
    assert receipt.read_bytes() == original and list(a.state.iterdir()) == [receipt]


@pytest.mark.parametrize("source", ["checkout", "image", "opt-out"])
def test_first_install_and_replay_keep_the_same_device_boundary(tmp_path, monkeypatch, source):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(core, "check_operator_socket", lambda *_: None)
    monkeypatch.setattr(core.os, "umask", lambda *_: None)
    locks = importlib.import_module("offline_execution_lock")
    monkeypatch.setattr(locks, "initialize_fresh_lock", lambda *_: {})
    monkeypatch.setattr(locks, "fresh_lock_fields", lambda *_: None)
    target = {"daemon_name": "synthetic"}
    monkeypatch.setattr(
        importlib.import_module("client"), "target", lambda *_: ("docker", {"target": target})
    )
    monkeypatch.setattr(
        importlib.import_module("fresh_docker_target"), "capture_fresh_docker", lambda *_: target
    )

    def fake_docker(argv, **kwargs):
        if "ps" in argv:
            return ""
        assert "info" in argv
        return "synthetic" if argv[-1] == "{{.Name}}" else '["name=rootless"]'

    monkeypatch.setattr(core, "run", fake_docker)
    monkeypatch.setattr(core, "core", lambda *_: {"api": [CID, IID], "pg": [CID, IID]})
    monkeypatch.setattr(core, "check_live", lambda *_: None)
    builds = []
    monkeypatch.setattr(inst, "image", lambda *a: builds.append(a[-2:]) or IID)
    installed = []
    monkeypatch.setattr(inst, "install", lambda *a: installed.append(a[-1]))
    monkeypatch.setattr(inst, "verify", lambda *_: {"composed": True})
    a = site(tmp_path, action="install", docker="unused")
    if source == "checkout":
        monkeypatch.setattr(core, "check_checkout", lambda path: None)
        a.earlink_checkout = tmp_path
    elif source == "image":
        a.device_worker_image = IID
    else:
        a.device_exchange = False
    first = core.main(a)
    assert bool(first["device_exchange"]) is (source != "opt-out")
    assert installed == ([] if source == "opt-out" else [IID])
    assert builds == {"checkout": [(None, tmp_path)], "image": [(IID, None)], "opt-out": []}[source]
    original = (a.state / "installed.json").read_bytes()
    a.earlink_checkout = None
    a.device_exchange = None
    assert core.main(a) == first
    a.action = "verify"
    assert core.main(a) == first
    assert len(builds) == len(installed) == int(source != "opt-out")
    assert (a.state / "installed.json").read_bytes() == original


def test_offline_plan_rejects_missing_or_untrusted_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    a = site(tmp_path)
    a.state.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="unmanaged"):
        core.main(a)
    receipt = a.state / "installed.json"
    core.write_new(receipt, {"site": {"device_exchange": 1}})
    with pytest.raises(ValueError, match="invalid installed site"):
        core.main(a)
    receipt.chmod(0o644)
    with pytest.raises(ValueError, match="untrusted receipt"):
        core.main(a)


def test_networkless_pin_and_import_probe_including_oci_pull(tmp_path):
    calls = []

    def docker(*cmd):
        calls.append(cmd)
        if cmd[:3] == ("image", "inspect", "--format"):
            if cmd[3] == "{{.Id}}":
                return IID
            if len(calls) == 1:
                raise ValueError("uncached")
            return json.dumps([OCI])
        if cmd[:2] == ("image", "inspect"):
            return json.dumps([dict(Id=IID, Config=dict(User="10001:10001", Volumes=None))])
        return ""

    assert inst.image(docker, tmp_path, core, OCI) == IID
    assert ("pull", "--platform", "linux/amd64", OCI) in calls
    probe = calls[-1]
    assert (
        "--network=none" in probe
        and "--cap-drop=ALL" in probe
        and "--mount" not in probe
        and IID in probe
    )


def test_worker_only_mounts_and_identity(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(rt, "mount_pins", lambda root: {"pins": "tested separately"})
    pin = inst.create_worker(lambda *a: calls.append(a) or CID, tmp_path, core, GEN, NET, IID)
    assert pin["id"] == CID and pin["image"] == IID and pin["network"] == NET
    args = calls[0]
    assert (
        "--network=" + NET in args
        and "--privileged" not in args
        and "--read-only" in args
        and "--restart=no" in args
        and "-p" not in args
    )
    assert args[-len(rt.WORK) :] == tuple(rt.WORK)
    mounts = [args[i + 1] for i, x in enumerate(args) if x == "--mount"]
    assert len(mounts) == 5 and all(
        "docker.sock" not in x
        and "api-run" not in x
        and "bootstrap" not in x
        and "api-config" not in x
        for x in mounts
    )
    assert sum(x.endswith(",readonly") for x in mounts) == 2


def test_projection_of_new_module_dirs(tmp_path, monkeypatch):
    for name in ("api-config", "api-run"):
        (tmp_path / "mapped" / name).mkdir(parents=True)
    who = []
    monkeypatch.setattr(os, "chown", lambda p, u, g: who.append((p, u, g)))
    monkeypatch.setattr(os, "fchown", lambda *a: None)
    container_setup.setup_device(tmp_path, "https://ear.example")
    cfg = json.loads((tmp_path / "device-exchange/config/worker.json").read_bytes())
    cli = json.loads((tmp_path / "mapped/api-config/device-socket.json").read_bytes())
    cfg2 = json.loads((tmp_path / "device-exchange/config/exchange.json").read_bytes())
    assert cli["bearer"] == cfg["bearer"] and len(cli["bearer"]) > 40
    assert len(who) == 5 and all(a[1:] == (10001, 10001) for a in who)
    assert "accounts" not in cfg2 and cfg2["state_dir"] != cfg2["materials_root"]
    assert (
        cli["socket_path"] == "/ear-c32/device-rpc/worker.sock"
        and cfg["socket_path"] == "/exchange/rpc/worker.sock"
    )
    assert cfg["directory_file"] == "/exchange/directory/accounts.json"
    assert (tmp_path / "mapped/api-config/device-socket.json").stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        container_setup.setup_device(tmp_path, "https://ear.example")


def test_derived_runtime_layout_never_receives_worker_rpc(tmp_path, monkeypatch):
    root = tmp_path / "root"
    r = root / "mapped-release/rootfs"
    r.mkdir(parents=True)
    for n in [*core.DIRS, "device-rpc"]:
        (root / "private/mapped" / n).mkdir(parents=True)
    (root / "private/storage-sockets").mkdir()
    asm, b = runtime_files.derive(
        root,
        core.DIRS,
        core.API_CONFIG,
        "0" * 64,
        dict(Id=CID, Image=IID, Path=rt.PY, Args=["-I"]),
        {},
        {},
        device=True,
    )
    binds = {a["target"]: a for a in b["api_binds"]}
    assert "lifecycle_profile" not in b
    assert "device_never_generation" not in b
    assert not any(spec["extra_argv"][:1] == ["purge"] for spec in asm["launches"])
    with pytest.raises(ValueError, match="seven API mounts"):
        runtime_files.derive(
            root, core.DIRS, core.API_CONFIG, "0" * 64, {}, {}, {}, device=True, generation="f" * 64
        )
    assert len(binds) == 8 and binds["/ear-c32/device-rpc"]["read_only"]
    assert all(
        not any(a["target"] in {"/ear-c32/device-rpc", "/ear-c32/api-run"} for a in launch["binds"])
        for launch in asm["launches"]
    )


@pytest.mark.parametrize(
    "drift",
    [
        "none",
        "name-not-id",
        "network-id",
        "extra-network",
        "volume",
        "writable-directory",
        "mount-inode",
        "privileged",
        "host-port",
        "image",
    ],
)
def test_deployed_container_topology_rejects_drift(tmp_path, monkeypatch, drift):
    vols = rt.volumes(tmp_path)
    pins = {key: [1, n] for n, key in enumerate(vols)}
    monkeypatch.setattr(rt, "mount_pins", lambda root: pins)
    pin = {
        "id": CID,
        "image": IID,
        "generation": GEN,
        "name": GEN + "-device-x",
        "network": NET,
        "mount_pins": dict(pins),
    }
    hc = dict(
        NetworkMode=NET,
        Privileged=False,
        ReadonlyRootfs=True,
        CapDrop=["ALL"],
        CapAdd=None,
        PortBindings={},
        PublishAllPorts=False,
        Devices=[],
        GroupAdd=None,
        SecurityOpt=["no-new-privileges:true"],
        RestartPolicy={"Name": "no"},
        PidMode="",
        AutoRemove=False,
    )
    nd = {GEN + "-device": {"NetworkID": NET}}
    mounts: list[dict[str, object]] = [
        dict(Type="bind", Destination=k, Source=str(p), RW=rw) for k, (p, rw) in vols.items()
    ]
    item = dict(
        Id=CID,
        Image=IID,
        Name="/" + pin["name"],
        Path=rt.PY,
        Args=rt.WORK,
        Config={"User": "10001:10001", "Labels": {"ear.device.generation": GEN}},
        HostConfig=hc,
        NetworkSettings={"Networks": nd},
        Mounts=mounts,
        State=dict(Paused=False, Restarting=False, Dead=False, Status="running", Running=True),
    )
    if drift == "name-not-id":
        hc["NetworkMode"] = GEN + "-device"
    if drift == "network-id":
        nd[GEN + "-device"]["NetworkID"] = "f" * 64
    if drift == "extra-network":
        nd["bridge"] = {"NetworkID": "f" * 64}
    if drift == "volume":
        mounts.append(dict(Type="bind", Destination="/host", Source="/", RW=True))
    if drift == "writable-directory":
        next(m for m in mounts if m["Destination"] == "/exchange/directory")["RW"] = True
    if drift == "mount-inode":
        pin["mount_pins"] = {}
    if drift == "privileged":
        hc["Privileged"] = True
    if drift == "host-port":
        hc["PortBindings"] = {"8888/tcp": []}
    if drift == "image":
        item["Image"] = NEW
    worker = rt.Worker(lambda *args: json.dumps([item]), tmp_path, "f" * 64, pin)
    if drift in ("none", "name-not-id"):
        assert worker.running()
    else:
        with pytest.raises(ValueError):
            worker.running()


class Control:
    def __init__(self):
        self.desired = {"enabled": False, "revision": 0}
        self.observed = None

    def read(self):
        return self.desired, self.observed

    def ack(self, desired):
        assert self.desired == desired
        self.observed = desired


class Process:
    def __init__(self):
        self.revision = None
        self.up = False
        self.available = False
        self.calls = []

    def start(self):
        self.calls.append("start")
        self.up = True

    def stop(self):
        self.calls.append("stop")
        self.up = False

    def running(self):
        return self.up

    def ready(self):
        return self.available


def test_reconciles_ack_only_after_real_state_and_restarts_without_api():
    c = Control()
    p = Process()
    rt.reconcile_once(c, p)
    assert c.observed == c.desired and p.calls == []
    c.desired = {"revision": 1, "enabled": True}
    for _ in range(2):
        rt.reconcile_once(c, p)
    assert p.calls == ["start"] and c.observed == {"revision": 0, "enabled": False}
    p.available = True
    rt.reconcile_once(c, p)
    assert c.observed == c.desired
    c.desired = {"revision": 2, "enabled": True}
    rt.reconcile_once(c, p)
    assert p.calls == ["start", "stop", "start"] and c.observed == c.desired
    p.up = False
    rt.reconcile_once(c, p)
    assert p.calls[-1] == "start"
    c.desired = {"revision": 3, "enabled": False}
    rt.reconcile_once(c, p)
    assert p.calls[-1] == "stop" and c.observed == c.desired


@pytest.mark.parametrize(
    "value",
    [
        {"revision": True, "enabled": True},
        {"revision": 0, "enabled": "true"},
        {"revision": 1, "enabled": False, "command": "x"},
        {"revision": 2**53, "enabled": True},
    ],
)
def test_untrusted_intent_never_invokes_docker(value):
    c = Control()
    c.desired = value
    p = Process()
    with pytest.raises(ValueError):
        rt.reconcile_once(c, p)
    assert p.calls == []


def test_real_file_protocol_refuses_symlink_and_stale_ack(tmp_path):
    tmp_path.chmod(0o700)

    def cli(request):
        return subprocess.run(
            [sys.executable, "-IB", "-c", rt.FILE_IO, str(tmp_path)],
            input=json.dumps(request),
            capture_output=True,
            text=True,
        )

    assert json.loads(cli(None).stdout) == [dict(enabled=False, revision=0), None]
    desired = tmp_path / "desired.json"
    desired.write_text('{"revision":2,"enabled":true}')
    desired.chmod(0o600)
    assert (
        cli(dict(revision=1, enabled=False)).returncode == 0
        and not (tmp_path / "observed.json").exists()
    )
    assert cli(dict(revision=2, enabled=True)).returncode == 0 and json.loads(cli(None).stdout)[
        1
    ] == dict(revision=2, enabled=True)
    desired.unlink()
    desired.symlink_to(tmp_path / "observed.json")
    assert cli(None).returncode != 0


def test_independent_selection_never_activates_two_generations(tmp_path, monkeypatch):
    root = tmp_path
    host = root / "host"
    pins = host / "device-images"
    pins.mkdir(parents=True)
    old = dict(id="a" * 64, generation=GEN, image=IID, network=NET, name=GEN + "-old")
    core.write_new(host / "device-worker.json", old)
    core.write_new(pins / (IID[7:] + ".json"), old)
    active = {old["id"]: False, CID: False}
    desired = {"revision": 3, "enabled": False}
    ctrl = NS(read=lambda: [desired, desired])
    monkeypatch.setattr(inst, "verify", lambda *a: None)
    monkeypatch.setattr(rt, "Control", lambda *a: ctrl)
    monkeypatch.setattr(rt, "Worker", lambda d, r, a, p: NS(running=lambda: active[p["id"]]))
    monkeypatch.setattr(inst, "image", lambda d, r, c, s, checkout: s)
    monkeypatch.setattr(
        inst, "create_worker", lambda d, r, c, g, n, i: dict(old, id=CID, image=i, name=g + "-new")
    )
    receipt = {"containers": {"api": ["b" * 64, IID]}}
    r = inst.update(None, root, receipt, core, NEW)
    assert (
        r["previous_image"] == IID
        and rt.private(host / "device-worker.json")["id"] == CID
        and not any(active.values())
    )
    active[CID] = True
    with pytest.raises(ValueError, match="disable"):
        inst.update(None, root, receipt, core, IID)
    assert rt.private(host / "device-worker.json")["image"] == NEW
    active[CID] = False
    r = inst.update(None, root, receipt, core, IID)
    assert r["worker_image"] == IID and rt.private(host / "device-worker.json") == old


@pytest.mark.parametrize(
    "args", [[], ["account-purge-v1"], ["device-exchange"], ["device-exchange", "account-purge-v1"]]
)
def test_actual_one_shot_genesis_is_exclusive(tmp_path, run_genesis, args):
    result = run_genesis(*args)
    if len(args) > 1:
        assert result.returncode != 0
        assert result.stderr.rstrip().endswith("ValueError: invalid genesis profile")
        assert not list(tmp_path.iterdir())
        return
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "device-exchange/config/worker.json").is_file() == (
        args == ["device-exchange"]
    )
    for name in ["api-config/device-never.json", "directory/.device-never.json"]:
        assert (tmp_path / "mapped" / name).is_file() == (args == ["account-purge-v1"])
    assert not (tmp_path / "mapped/api-config/purge-admitted.json").exists()


@pytest.mark.parametrize(
    "drift",
    [
        None,
        "purge",
        "no-purge-flag",
        "env",
        "extra-env",
        "rw-rpc",
        "foreign-source",
        "extra-bind",
        "undeclared",
    ],
)
def test_live_worker_api_requires_its_own_non_purge_wiring(tmp_path, drift):
    env = [
        "EAR_API_ACCOUNT_PURGE=0",
        "EAR_API_DEVICE_MODULE_DIR=/ear-c32/api-run/device-module",
        "EAR_API_DEVICE_SOCKET_CONFIG=/ear-c32/api-config/device-socket.json",
    ]
    dirs = [*core.DIRS, "storage-sockets", "device-rpc"]
    mounts = [
        dict(
            Type="bind",
            Destination="/ear-c32/" + n,
            RW=n not in {"api-config", "storage-sockets", "device-rpc"},
            Source=str(tmp_path / "private" / (n if n == "storage-sockets" else "mapped/" + n)),
        )
        for n in dirs
    ]
    if drift == "purge":
        env[0] = "EAR_API_ACCOUNT_PURGE=1"
    if drift == "no-purge-flag":
        env.pop(0)
    if drift == "env":
        env.pop()
    if drift == "extra-env":
        env.append("EAR_API_DEVICE_REWRITTEN_INGRESS=1")
    if drift == "rw-rpc":
        mounts[-1]["RW"] = True
    if drift == "foreign-source":
        mounts[0]["Source"] = str(tmp_path / "foreign")
    if drift == "extra-bind":
        mounts.append(dict(Type="bind", Destination="/extra", RW=True, Source="/extra"))
    info = dict(
        Id=CID,
        Image=IID,
        Config={"Labels": {"ear.fresh.generation": GEN}, "Env": env},
        HostConfig=dict(
            NetworkMode="none",
            PortBindings={},
            ReadonlyRootfs=True,
            Privileged=False,
            CapDrop=["ALL"],
            CapAdd=[],
            SecurityOpt=["no-new-privileges:true"],
        ),
        State={"Running": True, "Health": {"Status": "healthy"}},
        Mounts=mounts,
    )

    def verify():
        core.check_live(
            lambda *_: json.dumps([info]),
            GEN + "-api",
            CID,
            IID,
            GEN,
            None,
            None if drift == "undeclared" else tmp_path,
        )

    if drift:
        with pytest.raises(ValueError):
            verify()
    else:
        verify()
