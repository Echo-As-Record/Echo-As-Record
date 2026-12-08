"""Build, pin and supervise the opt-in network endpoint; installer side only."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import tempfile
from pathlib import Path

import device_runtime as rt


def image(docker, root, core, requested, checkout=None):
    if requested is None:
        import build_device_image as builder

        if checkout is None:
            raise ValueError(core.DEVICE_IMAGE_REQUIRED)
        build = root / "host/build-client"
        build.mkdir(mode=0o700, exist_ok=True)
        iid = build / ("device-" + secrets.token_hex(12) + ".iid")
        with tempfile.TemporaryDirectory(dir=build) as tmp:
            archive = Path(tmp) / "sdk.tar"
            rt.need(
                builder.sdk_archive(checkout, archive) == builder.ARCHIVE_SHA256,
                "private SDK differs from the reviewed immutable source",
            )
            docker(
                "buildx",
                "build",
                "--load",
                "--platform",
                "linux/amd64",
                "--secret",
                f"id=earlink_sdk,src={archive}",
                "-f",
                core.REPO / "deploy/Dockerfile.device-exchange",
                "--iidfile",
                iid,
                core.REPO,
            )
        requested = iid.read_text().strip()
    rt.need(core.worker_selector(requested), "invalid immutable worker image selector")
    if "@" in requested:
        try:
            refs = docker("image", "inspect", "--format", "{{json .RepoDigests}}", requested)
        except ValueError:
            docker("pull", "--platform", "linux/amd64", requested)
            refs = docker("image", "inspect", "--format", "{{json .RepoDigests}}", requested)
        rt.need(requested in json.loads(refs), "worker OCI digest does not match")
        requested = docker("image", "inspect", "--format", "{{.Id}}", requested)
    rt.need(isinstance(requested, str) and rt.IMAGE.fullmatch(requested), "invalid worker image ID")
    inspected = json.loads(docker("image", "inspect", requested))[0]
    rt.need(
        inspected["Id"] == requested
        and inspected["Config"]["User"] == "10001:10001"
        and not inspected["Config"].get("Volumes"),
        "unexpected device worker image identity/volumes",
    )
    # Ensure a wrongly pinned API-only image fails BEFORE publishing the selector.
    docker(
        "run",
        "--rm",
        "--pull=never",
        *core.BASE,
        "--memory=256m",
        "--entrypoint",
        rt.PY,
        requested,
        "-IB",
        "-c",
        "import ear_device_exchange.worker,earlink,iroh;"
        "from ear_device_exchange import DeviceExchange;"
        "assert callable(DeviceExchange.listener_ready)",
    )
    return requested


def require_managed_image(docker, core, selected):
    docker(
        "run",
        "--rm",
        "--pull=never",
        *core.BASE,
        "--user=10001:10001",
        "--entrypoint",
        rt.PY,
        selected,
        "-IB",
        "-c",
        "from ear_device_exchange.worker import _ManagedRoutes as R;"
        "assert {'purge_roots','purge_generation'} <= R.model_fields.keys()",
    )


def create_worker(docker, root, core, generation, network, worker_image, *, transaction=None):
    name = generation + "-device-" + worker_image[7:23]
    mounts = [
        s for dst, (src, rw) in rt.volumes(root).items() for s in core.mount(src, dst, not rw)
    ]
    ident = docker(
        "create",
        "--name",
        name,
        "--network=" + network,
        "--read-only",
        "--user=10001:10001",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true",
        "--restart=no",
        "--pids-limit=96",
        "--memory=256m",
        "--log-driver=none",
        "--pull=never",
        "--label=ear.device.generation=" + generation,
        *(["--label=ear.migration=" + transaction] if transaction is not None else []),
        "--entrypoint",
        rt.PY,
        *mounts,
        worker_image,
        *rt.WORK,
    )
    rt.need(rt.ID.fullmatch(ident), "invalid created worker identity")
    return dict(
        id=ident,
        image=worker_image,
        network=network,
        generation=generation,
        name=name,
        mount_pins=rt.mount_pins(root),
    )


def manager_unit(root, gen):
    # install.site_inputs restricts state to a single safe child of the operator home.
    script = root / "host/device-manager/device_runtime.py"
    rt.need(
        all(
            str(path).isascii() and all(ch.isalnum() or ch in "/._-" for ch in str(path))
            for path in (root, script)
        ),
        "unsafe service paths",
    )
    return (
        Path.home() / ".config/systemd/user" / (gen + "-device-manager.service"),
        f"""[Unit]
Description=Ear device exchange controller (fixed generation, no API network)
[Service]
Type=exec
ExecStart=/usr/bin/python3 -IB {script} {root}
UMask=0077
NoNewPrivileges=yes
Restart=on-failure
RestartSec=15s
[Install]
WantedBy=default.target
""",
    )


def install(docker, root, receipt, core, worker_image):
    site = receipt["site"]
    gen = site["name"]
    host = root / "host"
    frozen = host / "device-manager"
    pins = host / "device-images"
    unit, body = manager_unit(root, gen)
    rt.need(
        core.user_unit_absent(unit.name) and not os.path.lexists(unit),
        "existing device manager; refusing adoption",
    )
    # No published ports, no host network, no sharing the API/PG/account networks.
    # This is an outbound-capable, module-private rootless network; not an egress ACL.
    netname = gen + "-device"
    net = docker(
        "network",
        "create",
        "--driver=bridge",
        "--opt=com.docker.network.bridge.enable_icc=false",
        "--label=ear.device.generation=" + gen,
        netname,
    )
    rt.need(rt.ID.fullmatch(net), "invalid private module network ID")
    pin = create_worker(docker, root, core, gen, net, worker_image)
    process = rt.Worker(docker, root, receipt["containers"]["api"][0], pin)
    rt.need(not process.running(), "new worker must be stopped")
    frozen.mkdir(mode=0o700)
    pins.mkdir(mode=0o700)
    for source in (
        core.HERE / "device_runtime.py",
        core.REPO / "deploy/account-runtime/fresh_docker_target.py",
    ):
        dst = frozen / source.name
        shutil.copyfile(source, dst)
        dst.chmod(0o400)
    core.write_new(pins / (worker_image[7:] + ".json"), pin)
    core.write_new(host / "device-worker.json", pin)
    unit.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with unit.open("x") as file:
        file.write(body)
        file.flush()
        os.fsync(file.fileno())

    def ctl(*args):
        return core.run(["/usr/bin/systemctl", "--user", *args])

    ctl("daemon-reload")
    rt.need(
        ctl("show", "--property=FragmentPath", "--value", unit.name) == str(unit)
        and not ctl("show", "--property=DropInPaths", "--value", unit.name),
        "module manager definition drift",
    )
    ctl("enable", "--now", unit.name)
    rt.need(ctl("is-active", unit.name) == "active", "device manager unavailable")


def verify(docker, root, receipt, core):
    site = receipt["site"]
    unit, body = manager_unit(root, site["name"])
    rt.need(
        unit.resolve() == unit
        and unit.read_text() == body
        and core.run(["/usr/bin/systemctl", "--user", "is-active", unit.name]) == "active",
        "module supervisor unavailable",
    )
    rt.need(
        not core.run(
            ["/usr/bin/systemctl", "--user", "show", "--property=DropInPaths", "--value", unit.name]
        ),
        "unexpected module supervisor override",
    )
    host = root / "host"
    for src in (
        core.HERE / "device_runtime.py",
        core.REPO / "deploy/account-runtime/fresh_docker_target.py",
    ):
        p = host / "device-manager" / src.name
        s = p.lstat()
        rt.need(
            stat.S_ISREG(s.st_mode)
            and s.st_uid == os.getuid()
            and stat.S_IMODE(s.st_mode) == 0o400
            and p.read_bytes() == src.read_bytes(),
            "host controller differs from installed generation",
        )
    pin = rt.private(host / "device-worker.json")
    rt.need(
        rt.private(host / "device-images" / (pin["image"][7:] + ".json")) == pin,
        "module release receipt drift",
    )
    running = rt.Worker(docker, root, receipt["containers"]["api"][0], pin).running()
    return {"module": "device-exchange", "composed": True, "process_running": running}


def update(docker, root, receipt, core, requested, checkout=None):
    """Operator-only replacement of a DISABLED module; no API or account restart."""
    host = root / "host"
    pins = host / "device-images"
    api = receipt["containers"]["api"][0]
    worker_image = image(docker, root, core, requested, checkout)
    if receipt.get("site", {}).get("lifecycle_profile") == "account-purge-earlink-v1":
        require_managed_image(docker, core, worker_image)
    with rt.locked(host):
        verify(docker, root, receipt, core)
        old = rt.private(host / "device-worker.json")
        ctrl = rt.Control(docker, api)
        desired, observed = ctrl.read()

        def stopped(pin):
            return not rt.Worker(docker, root, api, pin).running()

        rt.need(
            rt.row(desired)["enabled"] is False and desired == observed and stopped(old),
            "disable device exchange and wait for host acknowledgment before update",
        )
        target = pins / (worker_image[7:] + ".json")
        if os.path.lexists(target):
            new = rt.private(target)
            rt.need(
                new["image"] == worker_image
                and new["generation"] == old["generation"]
                and new["network"] == old["network"],
                "unknown historical worker image",
            )
        else:
            new = create_worker(docker, root, core, old["generation"], old["network"], worker_image)
            rt.need(stopped(new), "unexpected running candidate")
            core.write_new(target, new)
        rt.need(
            stopped(old) and stopped(new) and ctrl.read() == [desired, observed],
            "changed while staging worker; selection unchanged",
        )
        tmp = host / ("device-selector-" + secrets.token_hex(12))
        core.write_new(tmp, new)
        os.replace(tmp, host / "device-worker.json")
        fd = os.open(host, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return {
        "stage": "device-worker-selected",
        "worker_image": worker_image,
        "running": False,
        "previous_image": old["image"],
    }
