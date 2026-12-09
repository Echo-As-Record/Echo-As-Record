"""Local-only, opt-in proof for the separate Compose confinement fixture."""

import json
import os
import secrets
import subprocess
from pathlib import Path

import pytest
import yaml

DIRECTORY = Path(__file__).resolve().parents[1] / "deploy/portable/compose-isolation"
PROFILE = DIRECTORY / "proof.yaml"
CAPS = {"CHOWN", "SETGID", "SETUID", "SYS_CHROOT"}


def test_profile_is_private_and_fixed():
    config = yaml.safe_load(PROFILE.read_bytes())
    assert config["volumes"] == {"pool": {}}
    assert set(config["services"]) == {"proof"}
    service = config["services"]["proof"]
    assert set(service.pop("cap_add")) == CAPS
    assert service == {
        "build": {"context": ".", "network": "none"},
        "user": "0:0",
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "network_mode": "none",
        "ipc": "private",
        "restart": "no",
        "volumes": ["pool:/pool"],
    }


def check_created(container, project):
    spec = container["Config"]
    host = container["HostConfig"]
    assert spec["Labels"]["com.docker.compose.project"] == project
    assert spec["User"] == "0:0"
    assert spec["Entrypoint"] == ["/usr/local/bin/python3.12", "-IBS", "/opt/prove.py"]
    assert not spec["Cmd"]
    assert host["NetworkMode"] == "none" and not host["PortBindings"]
    assert host["IpcMode"] == "private" and host["PidMode"] in ("", "private")
    assert not host["Privileged"] and host["ReadonlyRootfs"]
    # Compose short volume syntax may appear in Binds; verify its type via Mounts below.
    assert not host["Binds"] or host["Binds"] == [f"{project}_pool:/pool:rw"]
    assert not host["Devices"] and not host["VolumesFrom"]
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["CapDrop"] == ["ALL"]
    assert {cap.removeprefix("CAP_") for cap in host["CapAdd"]} == CAPS
    assert [(m["Type"], m["Name"], m["Destination"]) for m in container["Mounts"]] == [
        ("volume", f"{project}_pool", "/pool")
    ]


@pytest.mark.skipif(
    os.environ.get("EAR_RUN_COMPOSE_ISOLATION") != "1",
    reason="requires an explicitly selected local Docker + Compose test engine",
)
def test_two_stock_python_processes_in_disposable_compose():
    test_profile_is_private_and_fixed()
    env = {key: os.environ[key] for key in ("HOME", "PATH", "DOCKER_CONFIG") if key in os.environ}
    project = "earproof" + secrets.token_hex(12)

    def run(*args):
        return subprocess.check_output(args, cwd=DIRECTORY, env=env, text=True, timeout=180).strip()

    host = os.environ.get("DOCKER_HOST") or run(
        "docker",
        "context",
        "inspect",
        "--format",
        '{{(index .Endpoints "docker").Host}}',
        os.environ.get("DOCKER_CONTEXT") or run("docker", "context", "show"),
    )
    if not host.startswith("unix:///"):
        pytest.fail("local Unix Docker endpoint required")
    docker = ["docker", "--host", host]
    compose = [*docker, "compose", "--env-file", os.devnull, "-f", str(PROFILE), "-p", project]
    model = json.loads(run(*compose, "config", "--format", "json"))
    assert model["name"] == project
    assert model["volumes"] == {"pool": {"name": f"{project}_pool"}}
    assert set(model["services"]) == {"proof"} and not model.get("networks")
    service = model["services"]["proof"]
    assert service["build"]["context"] == str(DIRECTORY)
    assert not service.get("container_name")
    assert service.get("image", project + "-proof") == project + "-proof"
    filters = ["--filter", f"label=com.docker.compose.project={project}"]

    def assert_empty():
        assert not run(*docker, "ps", "-aq", *filters)
        assert f"{project}_pool" not in run(*docker, "volume", "ls", "-q").splitlines()
        assert not run(*docker, "image", "ls", "-q", project + "-proof:latest")

    assert_empty()
    try:
        run(*compose, "create", "--build")
        (cid,) = run(*docker, "ps", "-aq", *filters).splitlines()
        check_created(json.loads(run(*docker, "inspect", cid))[0], project)
        output = run(*docker, "start", "-a", cid)
        status = json.loads(run(*docker, "inspect", cid))[0]["State"]
        assert status["Status"] == "exited" and status["ExitCode"] == 0
        assert output.startswith("PASS: two stock CPython tenants; peer auth denied;")
    finally:
        run(*compose, "down", "--volumes", "--rmi", "local")
        assert_empty()
