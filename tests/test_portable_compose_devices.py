"""Default device overlay: no handoff, personal runtime or mutable controller access."""

import json
import os
import runpy
import secrets
import shutil
import socket
import stat
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / "compose.override.yaml"
LEGACY_OVERLAY = ROOT / "compose.devices.yaml"
SITE = "https://ear.example.test"
MODULE = "/v1/admin/device-exchange/module"
SETTINGS = "/v1/admin/device-exchange/settings"


def _check_mounts(worker):
    mounts = worker["volumes"]
    assert len(mounts) == 5
    for m in mounts:
        assert m["type"] == "volume" and m["source"] == "state"
        assert m["volume"] == {"subpath": m["target"].removeprefix("/state/"), "nocopy": True}
    assert {m["target"]: m.get("read_only", False) for m in mounts} == {
        "/state/data/identity": True,
        "/state/data/devices/control": True,
        "/state/data/devices/rpc": False,
        "/state/data/devices/materials": False,
        "/state/data/devices/state": False,
    }


def test_default_device_overlay_is_compatible_and_least_privilege():
    assert OVERLAY.resolve(strict=True) == LEGACY_OVERLAY
    spec = yaml.safe_load(OVERLAY.read_text())
    assert spec["networks"] == {"device_egress": {"driver": "bridge"}}
    services = spec["services"]
    assert set(services) == {"core", "bootstrap", "devices"}
    assert services["core"] == {"environment": {"EAR_PORTABLE_DEVICE_COMPOSE": "1"}}
    bootstrap = services["bootstrap"]
    assert bootstrap["command"] == ["bootstrap-devices"]
    assert "${EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN:?" in str(bootstrap["environment"])
    worker = services["devices"]
    assert worker["image"].startswith("${EAR_PORTABLE_DEVICE_IMAGE:?")
    assert worker["pull_policy"] == "never"
    assert worker["entrypoint"] == [
        "/app/.venv/bin/python",
        "-IB",
        "-m",
        "ear_device_exchange.runtime",
    ]
    assert worker["command"] == ["/state/data"]
    assert worker["depends_on"] == {"core": {"condition": "service_healthy"}}
    assert worker["user"] == "10001:10001" and worker["read_only"] is True
    assert worker["networks"] == ["device_egress"]
    assert worker["cap_drop"] == ["ALL"]
    assert worker["security_opt"] == ["no-new-privileges:true"]
    assert not set(worker) & {
        "build",
        "ports",
        "expose",
        "network_mode",
        "privileged",
        "cap_add",
        "devices",
        "environment",
        "env_file",
        "secrets",
        "volumes_from",
        "pid",
        "ipc",
    }
    _check_mounts(worker)


def test_compose_default_legacy_and_public_config(tmp_path):
    """Only render a synthetic checkout, never inspect images or start services."""
    binary = os.environ.get("EAR_COMPOSE_BIN") or shutil.which("docker-compose")
    if binary:
        cli = [binary]
    elif docker := shutil.which("docker"):
        cli = [docker, "compose"]
        if subprocess.run([*cli, "version"], capture_output=True, timeout=10).returncode:
            pytest.skip("Compose plugin unavailable; set EAR_COMPOSE_BIN")
    else:
        pytest.skip("Compose CLI unavailable; set EAR_COMPOSE_BIN")

    # Default discovery includes .env and compose.override.yaml. Do not inherit
    # shell COMPOSE_FILE, profiles, site settings or an operator's real .env.
    for source in (ROOT / "compose.yaml", LEGACY_OVERLAY, OVERLAY):
        shutil.copyfile(source, tmp_path / source.name, follow_symlinks=False)
    env = {key: os.environ[key] for key in ("PATH", "HOME", "DOCKER_CONFIG") if key in os.environ}
    origin = "EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN"
    image = "EAR_PORTABLE_DEVICE_IMAGE"
    site = {origin: SITE + ":20001", image: "sha256:" + "a" * 64, "EAR_PORT": "18286"}

    def render(*flags, variables=None, missing=None):
        result = subprocess.run(
            [*cli, "-p", "earconfigtest", *flags, "config", "--format", "json"],
            cwd=tmp_path,
            env=env | (variables or {}),
            capture_output=True,
            text=True,
            timeout=15,
        )
        if missing:
            assert result.returncode != 0 and missing in result.stderr
            return None
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    base = ("-f", "compose.yaml")
    legacy = (*base, "-f", LEGACY_OVERLAY.name)
    for key in (origin, image):
        incomplete = {k: v for k, v in site.items() if k != key}
        render(variables=incomplete, missing=key)
        render(*legacy, variables=site | {key: ""}, missing=key)

    public = render(*base, "--env-file", os.devnull)
    assert isinstance(public, dict)
    assert set(public["services"]) == {"core", "bootstrap", "jail"}
    assert set(public["networks"]) == {"default"}
    assert "EAR_PORTABLE_DEVICE_COMPOSE" not in public["services"]["core"]["environment"]
    assert origin not in public["services"]["bootstrap"]["environment"]
    default = render(variables=site)
    assert isinstance(default, dict)
    assert default == render(*legacy, variables=site)
    assert default["volumes"] == public["volumes"]
    assert set(default["networks"]) == {"default", "device_egress"}
    services = default["services"]
    assert set(services) == {*public["services"], "devices"}
    assert services["jail"] == public["services"]["jail"]
    init = services["bootstrap"]
    assert init["network_mode"] == "none" and init["command"] == ["bootstrap-devices"]
    assert init["environment"] == {origin: site[origin], "EAR_PORT": site["EAR_PORT"]}
    core = services["core"]
    assert core["environment"] == {**init["environment"], "EAR_PORTABLE_DEVICE_COMPOSE": "1"}
    assert core["volumes"] == public["services"]["core"]["volumes"]
    assert core["ports"][0]["host_ip"] == "127.0.0.1"
    worker = services["devices"]
    assert worker["image"] == site[image] and worker["pull_policy"] == "never"
    assert set(worker["networks"]) == {"device_egress"} and not worker.get("ports")
    _check_mounts(worker)

    dotenv = tmp_path / ".env"
    dotenv.write_text("".join(f"{k}={v}\n" for k, v in site.items()))
    assert render() == default
    assert render(variables={"COMPOSE_FILE": "compose.yaml"}) == render(*base)
    assert render(*base, "--env-file", os.devnull) == public
    dotenv.write_text("COMPOSE_FILE=compose.yaml\n")
    assert render() == public
    assert render("--env-file", os.devnull, variables=site) == default


def test_overlay_bootstrap_is_restart_safe_and_refuses_unsafe_roots(tmp_path):
    install = runpy.run_path(str(ROOT / "deploy/portable/compose_server.py"))["bootstrap_devices"]
    for origin in (None, "http://ear.example.test", SITE + "/", "https://EXAMPLE.test"):
        with pytest.raises(ValueError):
            install(tmp_path, 18186, origin)
    assert not list(tmp_path.iterdir())
    install(tmp_path, 18186, SITE)
    data = tmp_path / "data"
    names = ("identity", "devices/control", "devices/rpc", "devices/state", "devices/materials")
    for name in names:
        assert stat.S_IMODE((data / name).stat().st_mode) == 0o700
    handoff = tmp_path / "handoff/owner.json"
    initial = handoff.stat().st_ino
    install(tmp_path, 18186, SITE)
    assert handoff.stat().st_ino == initial
    with pytest.raises(ValueError):
        install(tmp_path, 18187, SITE)
    (data / "devices/rpc").chmod(0o755)
    with pytest.raises(ValueError):
        install(tmp_path, 18186, SITE)
    (data / "devices/rpc").chmod(0o700)
    (data / "devices/state").rename(data / "devices/saved")
    (data / "devices/state").symlink_to(data / "devices/saved")
    with pytest.raises(ValueError):
        install(tmp_path, 18186, SITE)


def test_device_bootstrap_preserves_public_installation_and_transferred_handoff(tmp_path):
    from ear_api.portable_bootstrap import initialize

    for name in ("data", "config", "handoff"):
        (tmp_path / name).mkdir(mode=0o700)
    data = tmp_path / "data"
    config = tmp_path / "config/api.json"
    handoff = tmp_path / "handoff/owner.json"
    initialize(data, config, handoff, 18286)
    assert handoff.resolve(strict=True) == tmp_path / "handoff/owner.json"
    handoff.unlink()  # The original owner already transferred their credential.
    accounts = data / "identity/accounts.json"

    def identity():
        # Reads may update atime; the original descriptors must not be reissued.
        return [(s.st_ino, s.st_mtime_ns) for s in (config.stat(), accounts.stat())]

    original = identity()
    install = runpy.run_path(str(ROOT / "deploy/portable/compose_server.py"))["bootstrap_devices"]
    with pytest.raises(ValueError):
        install(tmp_path, 18286, None)
    assert not (data / "devices").exists()
    install(tmp_path, 18286, SITE + ":20001")
    initialize(data, config, handoff, 18286)  # Switching back does not reset the site.
    assert (data / "devices/control").is_dir()
    assert not handoff.exists()
    assert identity() == original


def test_build_uses_locked_archive_only_on_local_default_builder(tmp_path, monkeypatch):
    recipe = runpy.run_path(str(ROOT / "deploy/portable/compose_devices.py"))
    checkout = tmp_path / "private-checkout"
    iid = tmp_path / "image.id"
    host = "unix:///var/run/docker.sock"
    with pytest.raises(ValueError):
        recipe["build"](ROOT, checkout, "tcp://docker.example.test", iid)
    calls = []

    def archive(source, dest):
        assert source == checkout
        assert stat.S_IMODE(dest.parent.stat().st_mode) == 0o700
        return "verified"

    monkeypatch.setenv("GITHUB_TOKEN", "test-git-secret")
    monkeypatch.setenv("BUILDKIT_HOST", "tcp://remote.example.test")
    monkeypatch.setattr(
        runpy, "run_path", lambda _: {"sdk_archive": archive, "ARCHIVE_SHA256": "verified"}
    )
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: calls.append((cmd, kwargs)))
    recipe["build"](ROOT, checkout, host, iid)
    ((cmd, kwargs),) = calls
    assert cmd[:7] == ["docker", "--host", host, "buildx", "build", "--builder", "default"]
    assert cmd[cmd.index("--secret") + 1].startswith("id=earlink_sdk,src=")
    assert "--build-arg" not in cmd and str(checkout) not in str(calls)
    assert "test-git-secret" not in str(calls) and "BUILDKIT_HOST" not in kwargs["env"]
    assert kwargs["input"].startswith((ROOT / "deploy/Dockerfile.device-exchange").read_bytes())
    assert b"ear_device_exchange.runtime" in kwargs["input"]
    assert b"site-packages/portable/devices.py" not in kwargs["input"]


def _toggle(web, enabled):
    current = web.get(MODULE).raise_for_status().json()
    assert current["enabled"] is not enabled
    action = "enable" if enabled else "disable"
    requested = web.put(MODULE, json={"action": action, "revision": current["revision"]})
    requested.raise_for_status()
    target = {"enabled": enabled, "revision": current["revision"] + 1}
    until = time.monotonic() + 60
    while time.monotonic() < until:
        if web.get(MODULE).raise_for_status().json()["observed"] == target:
            response = web.get(SETTINGS)
            if response.status_code == (200 if enabled else 503):
                return
        time.sleep(0.5)
    pytest.fail(f"device {action} not acknowledged or RPC availability incorrect")


@pytest.mark.skipif(
    os.environ.get("EAR_RUN_PORTABLE_COMPOSE_DEVICES") != "1", reason="local opt-in"
)
def test_real_isolated_device_lifecycle(tmp_path):
    # The worker must not contact a real relay or any online device in this smoke test.
    env = {
        k: v
        for k, v in os.environ.items()
        if k in {"PATH", "HOME", "DOCKER_CONFIG", "BUILDX_CONFIG", "TMPDIR"}
    }
    host = os.environ["DOCKER_HOST"]
    assert host.startswith("unix:///")
    cli = ["docker", "--host", host]
    project = "eardevtest" + secrets.token_hex(8)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    image = os.environ["EAR_PORTABLE_DEVICE_IMAGE"]
    env.update(
        EAR_PORT=port, EAR_PORTABLE_EXTERNAL_HTTPS_ORIGIN=SITE, EAR_PORTABLE_DEVICE_IMAGE=image
    )
    isolate = tmp_path / "isolate.yaml"
    isolate.write_text("networks:\n  device_egress:\n    internal: true\n")
    # Explicit -f turns off auto-discovery. Include the default device overlay
    # exactly once before the isolated network override.
    compose = [
        *cli,
        "compose",
        "--env-file",
        os.devnull,
        "-p",
        project,
        "-f",
        "compose.yaml",
        "-f",
        str(OVERLAY),
        "-f",
        str(isolate),
    ]

    def run(*cmd):
        return subprocess.check_output(cmd, env=env, cwd=ROOT, text=True).strip()

    assert run(*cli, "image", "inspect", image, "--format", "{{.Id}}") == image
    spec = json.loads(run(*compose, "config", "--format", "json"))
    assert spec["name"] == project
    assert spec["volumes"] == {v: {"name": f"{project}_{v}"} for v in ("state", "pool", "link")}
    assert set(spec["networks"]) == {"default", "device_egress"}
    assert spec["networks"]["device_egress"]["internal"] is True
    for key, cfg in spec["networks"].items():
        assert cfg["name"] == f"{project}_{key}" and not cfg.get("external")
    services = spec["services"]
    assert set(services) == {"core", "bootstrap", "jail", "devices"}
    for key, service in services.items():
        assert not service.get("privileged") and not service.get("container_name")
        assert service.get("image") == (image if key == "devices" else None)
        assert all(
            m["type"] == "volume" and m["source"] in spec["volumes"] for m in service["volumes"]
        )
        if key != "core":
            assert not service.get("ports")
    assert set(services["devices"]["networks"]) == {"device_egress"}
    _check_mounts(services["devices"])
    (mapping,) = services["core"]["ports"]
    assert (mapping["host_ip"], mapping["published"], mapping["target"]) == (
        "127.0.0.1",
        port,
        8086,
    )
    for args in (
        ["ps", "-aq", "--filter", f"name={project}"],
        ["ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"],
        ["volume", "ls", "-q", "--filter", f"name={project}"],
        ["network", "ls", "-q", "--filter", f"name={project}"],
        ["image", "ls", "-q", f"{project}-*"],
        ["ps", "-aq", "--filter", f"publish={port}"],
    ):
        assert not run(*cli, *args), "project or port collision"
    try:
        run(*compose, "up", "--build", "-d", "--wait", "--wait-timeout", "150")
        run(
            *compose,
            "exec",
            "-T",
            "devices",
            "sh",
            "-ec",
            'test "$(id -u)" = 10001 && test ! -e /state/handoff '
            "&& test ! -e /state/data/personal && test ! -e /state/config "
            "&& test ! -w /state/data/identity && test ! -w /state/data/devices/control "
            "&& test -w /state/data/devices/rpc",
        )
        with TemporaryDirectory(dir=tmp_path) as private:
            handoff = Path(private) / "owner.json"
            run(*compose, "cp", "bootstrap:/state/handoff/owner.json", str(handoff))
            token = json.loads(handoff.read_bytes())["credential"]
        headers = {
            "Host": SITE.removeprefix("https://"),
            "Origin": SITE,
            "Authorization": "Bearer " + token,
        }
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", trust_env=False, headers=headers
        ) as web:
            assert web.get(SETTINGS).status_code == 503
            _toggle(web, True)
            # Stop only this project's core. Keep the sidecar alive to exercise lease loss
            # (not Compose dependency propagation), then require fresh RPC authentication.
            sidecar = run(*compose, "ps", "-q", "devices")
            core = run(*compose, "ps", "-q", "core")
            assert sidecar and core
            run(*cli, "stop", core)
            run(
                *cli,
                "exec",
                sidecar,
                "/app/.venv/bin/python",
                "-IBc",
                "from pathlib import Path\nimport time\n"
                "for _ in range(100):\n"
                "    if not Path('/state/data/devices/rpc/device.sock').exists(): break\n"
                "    time.sleep(0.2)\n"
                "else: raise RuntimeError('worker retained RPC after core exit')",
            )
            run(*cli, "start", core)
            until = time.monotonic() + 60
            while time.monotonic() < until:
                try:
                    if web.get(SETTINGS).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                time.sleep(0.5)
            else:
                pytest.fail("device RPC unavailable after core restart")
            assert run(*compose, "ps", "-q", "devices") == sidecar
            _toggle(web, False)
            if python := os.environ.get("EAR_PORTABLE_DEVICE_CLIENT_PYTHON"):
                # Discover this exact project's disposable bridge, not any LAN address.
                nets = json.loads(
                    run(*cli, "inspect", "--format", "{{json .NetworkSettings.Networks}}", sidecar)
                )
                assert set(nets) == {project + "_device_egress"}
                net = nets[project + "_device_egress"]
                network = json.loads(run(*cli, "network", "inspect", net["NetworkID"]))[0]
                assert network["Internal"] and network["Name"] == project + "_device_egress"
                subnet = network["IPAM"]["Config"][0]
                subprocess.run(
                    [
                        python,
                        "-IB",
                        ROOT / "deploy/portable/accept_devices.py",
                        "--chrome",
                        os.environ["EAR_PORTABLE_CHROME"],
                        "--port",
                        port,
                        "--create-disposable-account",
                        "--ephemeral-bind",
                        "--isolated-bridge",
                        subnet["Subnet"],
                        subnet["Gateway"],
                        net["IPAddress"],
                    ],
                    input=json.dumps({"subject": "owner", "credential": token}).encode(),
                    env=env,
                    check=True,
                )
    finally:
        run(*compose, "down", "--volumes", "--rmi", "local")
