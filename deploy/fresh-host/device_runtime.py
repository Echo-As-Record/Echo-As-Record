"""Host-owned reconciliation of one pinned, initially stopped device worker.

No Docker authority or operator files are mounted into either business process.
The only API-controlled input is a bool and a bounded revision; names, commands,
mounts and images are never taken from that channel.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

PY = "/app/.venv/bin/python"
MODULE = "/ear-c32/api-run/device-module"
CLIENT = "/ear-c32/api-config/device-socket.json"
WORK = ["-I", "-B", "-m", "ear_device_exchange.worker", "/exchange/config/worker.json"]
ID = re.compile("[a-f0-9]{64}")
IMAGE = re.compile("sha256:[a-f0-9]{64}")


def need(ok, message):
    if not ok:
        raise ValueError(message)


def row(v):
    need(
        isinstance(v, dict)
        and v.keys() == {"revision", "enabled"}
        and type(v["enabled"]) is bool
        and type(v["revision"]) is int
        and 0 <= v["revision"] < 2**53,
        "invalid module intent",
    )
    return v


def reconcile_once(control, process):
    desired, observed = control.read()
    row(desired)
    if observed is not None:
        row(observed)
        need(
            observed["revision"] < desired["revision"] or observed == desired,
            "inconsistent receipt",
        )
    running = process.running()
    revision = desired["revision"]
    if not desired["enabled"]:
        if running:
            process.stop()
            if process.running():
                return
        process.revision = None
        if observed != desired:
            control.ack(desired)
        return
    # The web UI's restart command increments revision without changing enabled.
    if running and observed != desired and process.revision != revision:
        process.stop()
        if process.running():
            return
        running = False
    if not running:
        if process.start() is False:  # bounded crash backoff; keep accepting disable intents
            return
        process.revision = revision
    if observed != desired and process.ready():
        control.ack(desired)


# Execute these reviewed constants in the existing networkless API namespace as
# its ordinary UID. The helper never enters a worker-chosen path. CAS the ACK
# against the same lock used by the API; never override a newer request.
FILE_IO = """import json,sys
from ear_api.device_module import DeviceModule, _record
m=DeviceModule(sys.argv[1]); arg=json.load(sys.stdin)
with m.intent.locked(write=arg is not None) as fd:
 current=_record(m.intent.read(fd)) or {"revision":0,"enabled":False}
 if arg is None: print(json.dumps([current,_record(m.receipt.read(fd))]))
 elif current==arg: m.receipt.write(fd,json.dumps(arg).encode('ascii'))
"""
READY = """import asyncio,sys
from ear_api.device_config import configured_socket_exchange
async def go():
 c=configured_socket_exchange(sys.argv[1]);await c.start()
 try: await c.require_ready()
 finally: await c.close()
asyncio.run(go())"""


def private(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        st = os.fstat(f.fileno())
        need(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.getuid()
            and st.st_nlink == 1
            and stat.S_IMODE(st.st_mode) == 0o600
            and st.st_size < 32768,
            "untrusted module host receipt",
        )
        return json.loads(f.read(32768))


@contextmanager
def locked(host):
    # Separate from provisioning and runtime locks. A process death drops this lock.
    fd = os.open(host / "device-manager.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def volumes(root):
    private = root / "private"
    area = private / "device-exchange"
    return {
        "/exchange/config": (area / "config", False),
        "/exchange/state": (area / "state", True),
        "/exchange/materials": (area / "materials", True),
        "/exchange/rpc": (private / "mapped/device-rpc", True),
        "/exchange/directory": (private / "mapped/directory", False),
    }


def mount_pins(root):
    pins = {}
    for dst, (path, _) in volumes(root).items():
        i = path.lstat()
        need(
            path.resolve(strict=True) == path
            and stat.S_ISDIR(i.st_mode)
            and (i.st_uid, i.st_gid, stat.S_IMODE(i.st_mode)) == (110000, 110000, 0o700),
            "device mount is not a private mapped directory",
        )
        pins[dst] = [i.st_dev, i.st_ino]
    return pins


class Worker:
    def __init__(self, docker, root, api, pin):
        self.docker = docker
        self.root = root
        self.api = api
        self.pin = pin
        self.revision = None
        self.attempted = 0.0
        self.delay = 0.0
        need(
            ID.fullmatch(api)
            and ID.fullmatch(pin["id"])
            and IMAGE.fullmatch(pin["image"])
            and ID.fullmatch(pin["network"]),
            "invalid host-pinned identifiers",
        )

    def running(self):
        i = json.loads(self.docker("inspect", "--type=container", self.pin["id"]))[0]
        cfg = i["Config"]
        hc = i["HostConfig"]
        state = i["State"]
        mounts = i["Mounts"]
        need(
            i["Id"] == self.pin["id"]
            and i["Image"] == self.pin["image"]
            and i["Name"] == "/" + self.pin["name"]
            and i["Path"] == PY
            and i["Args"] == WORK
            and cfg["User"] == "10001:10001"
            and cfg["Labels"].get("ear.device.generation") == self.pin["generation"],
            "worker identity drift",
        )
        need(
            hc["NetworkMode"] in (self.pin["network"], self.pin["generation"] + "-device")
            and not hc["Privileged"]
            and hc["ReadonlyRootfs"]
            and hc["CapDrop"] == ["ALL"]
            and not hc["CapAdd"]
            and not hc["PortBindings"]
            and not hc["PublishAllPorts"]
            and not hc["Devices"]
            and not hc["GroupAdd"]
            and hc["SecurityOpt"] == ["no-new-privileges:true"]
            and hc["RestartPolicy"]["Name"] == "no"
            and hc["PidMode"] == ""
            and not hc["AutoRemove"],
            "worker isolation drift",
        )
        networks = i["NetworkSettings"]["Networks"] or {}
        need(
            len(networks) <= 1
            and set(networks) <= {self.pin["generation"] + "-device", self.pin["network"]}
            and all(
                v["NetworkID"] == self.pin["network"]
                or (not state["Running"] and not v["NetworkID"])
                for v in networks.values()
            )
            and (not state["Running"] or len(networks) == 1),
            "worker network drift",
        )
        need(
            self.pin["mount_pins"] == mount_pins(self.root), "worker data directory identity drift"
        )
        need(
            len(mounts) == 5
            and all(m["Type"] == "bind" for m in mounts)
            and {m["Destination"]: (Path(m["Source"]), m["RW"]) for m in mounts}
            == volumes(self.root),
            "worker mount drift",
        )
        need(
            not state["Paused"]
            and not state["Restarting"]
            and not state["Dead"]
            and state["Status"] in ("created", "running", "exited"),
            "worker state uncertain",
        )
        return state["Running"]

    def start(self):
        now = time.monotonic()
        if self.attempted and now < self.attempted + self.delay:
            return False
        self.delay = min(self.delay * 2, 60) if self.attempted and now - self.attempted < 120 else 6
        self.attempted = now
        need(not self.running(), "worker already running")
        # Docker can record a network by name until a container first runs. Check
        # the immutable network ID still owns that name before every (re)start.
        name = self.pin["generation"] + "-device"
        j = json.loads(self.docker("network", "inspect", self.pin["network"]))[0]
        need(
            j["Id"] == self.pin["network"]
            and j["Name"] == name
            and j["Driver"] == "bridge"
            and j["Labels"].get("ear.device.generation") == self.pin["generation"]
            and j["Options"].get("com.docker.network.bridge.enable_icc") == "false"
            and not j["Containers"],
            "device network not exclusively available",
        )
        self.docker("start", self.pin["id"])
        return True

    def stop(self):
        # Infinite grace: no hidden SIGKILL if a durable receipt is draining.
        # Host CLI has a bounded timeout. A timeout is unknown, not proof of stop.
        need(self.running(), "worker already stopped")
        self.docker("stop", "--time=-1", self.pin["id"])
        self.attempted = self.delay = 0.0

    def ready(self):
        try:
            self.docker("exec", self.api, PY, "-IB", "-c", READY, CLIENT)
            return self.running()
        except (ValueError, subprocess.SubprocessError):
            return False


class Control:
    def __init__(self, docker, api):
        self.docker = docker
        self.api = api

    def read(self):
        return json.loads(
            self.docker("exec", "-i", self.api, PY, "-IB", "-c", FILE_IO, MODULE, data="null")
        )

    def ack(self, r):
        self.docker(
            "exec", "-i", self.api, PY, "-IB", "-c", FILE_IO, MODULE, data=json.dumps(row(r))
        )


def loop(root):
    # This module and fresh_docker_target.py are copied into a private generation directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from fresh_docker_target import capture_fresh_docker

    host = root / "host"
    receipt = private(root / "installed.json")
    need(
        receipt["site"].get("device_exchange") is True
        and receipt["site"].get("lifecycle_profile") in (None, "account-purge-earlink-v1"),
        "not a device-worker generation",
    )
    target = receipt["docker"]["target"]
    api = receipt["containers"]["api"][0]
    cli = host / "docker-client/docker"
    sock = Path(receipt["site"]["docker_socket"])

    def check():
        need(capture_fresh_docker(cli, sock) == target, "host daemon or client drift")

    def docker(*args, data=None):
        check()
        r = subprocess.run(
            [cli, "--config", "/proc/self/fd", "--host", "unix://" + str(sock), *args],
            input=data,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=120,
            env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home()), "LANG": "C"},
        )
        check()
        need(r.returncode == 0, "module container command failed")
        return r.stdout.strip()

    check()
    need(docker("info", "--format", "{{.Name}}") == target["daemon_name"], "wrong daemon")
    process = None
    while True:
        with locked(host):
            pin = private(host / "device-worker.json")
            if process is None or process.pin != pin:
                process = Worker(docker, root, api, pin)
            reconcile_once(Control(docker, api), process)
        # Only one fixed, local, networkless control read per steady-state poll;
        # no relay probe in steady state and no rehash of the entire image or CLI.
        time.sleep(6)


if __name__ == "__main__":
    try:
        loop(Path(sys.argv[1]))
    except (ValueError, OSError, KeyError, subprocess.SubprocessError):
        sys.exit("device module controller stopped; check generation and process state")
