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


def check_created(container, project, *, service, daemon):
    spec = container["Config"]
    host = container["HostConfig"]
    assert spec["Labels"]["com.docker.compose.project"] == project
    assert spec["User"] == "0:0"
    script = "/opt/daemon.py" if daemon else "/opt/prove.py"
    assert spec["Entrypoint"] == ["/usr/local/bin/python3.12", "-IBS", script]
    if service:
        assert spec["Cmd"] == ["--service"]
    else:
        assert not spec["Cmd"]
    assert host["NetworkMode"] == "none" and not host["PortBindings"]
    assert host["IpcMode"] == "private" and host["PidMode"] in ("", "private")
    assert not host["Privileged"] and host["ReadonlyRootfs"]
    # Compose short volume syntax may appear in Binds; verify its type via Mounts below.
    names = {"pool", "link"} if daemon else {"pool"}
    assert not host["Binds"] or set(host["Binds"]) == {f"{project}_{n}:/{n}:rw" for n in names}
    assert not host["Devices"] and not host["VolumesFrom"]
    assert host["SecurityOpt"] == ["no-new-privileges:true"]
    assert host["CapDrop"] == ["ALL"]
    assert {cap.removeprefix("CAP_") for cap in host["CapAdd"]} == CAPS
    assert {(m["Type"], m["Name"], m["Destination"]) for m in container["Mounts"]} == {
        ("volume", f"{project}_{n}", f"/{n}") for n in names
    }


@pytest.mark.skipif(
    os.environ.get("EAR_RUN_COMPOSE_ISOLATION") != "1",
    reason="requires an explicitly selected local Docker + Compose test engine",
)
def test_two_stock_python_processes_in_disposable_compose():
    prove(service=False)


@pytest.mark.skipif(
    os.environ.get("EAR_RUN_COMPOSE_SERVICE_ISOLATION") != "1",
    reason="requires local Compose and Landlock ABI 6 or newer",
)
def test_async_service_processes_in_disposable_compose():
    prove(service=True)


@pytest.mark.skipif(
    os.environ.get("EAR_RUN_COMPOSE_SERVICE_ISOLATION") != "1",
    reason="requires local Compose and Landlock ABI 6 or newer",
)
def test_daemon_lease_and_recovery():
    prove(service=False, daemon=True)


def daemon_roundtrip(docker, run, cid, project, env):
    image = json.loads(run(*docker, "inspect", cid))[0]["Image"]
    claims = [secrets.token_hex(12) for _ in range(3)]
    starts = [
        {
            "op": "start",
            "claim": claim,
            "resume": False,
            "grant": {
                "database": "ear_c32_" + claim,
                "password": secrets.token_urlsafe(32),
                "writer": secrets.token_urlsafe(32),
                "broker": secrets.token_urlsafe(32),
                "port": 23456 + i,
            },
        }
        for i, claim in enumerate(claims)
    ]

    def run_client(uid):
        mode = "deny" if uid != 10001 else "run"
        result = subprocess.check_output(
            [
                *docker,
                "run",
                "--rm",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--user",
                f"{uid}:10001",
                "--mount",
                f"type=volume,src={project}_link,dst=/link,readonly",
                "--entrypoint",
                "/usr/local/bin/python3.12",
                "-i",
                image,
                "-IBS",
                "/opt/client.py",
            ],
            input=json.dumps({"mode": mode, "starts": starts}).encode(),
            env=env,
            timeout=55,
        )
        assert result.startswith(
            b"PASS: foreign peer refused" if mode == "deny" else b"PASS: two cross-container leases"
        )

    run(*docker, "start", cid)
    run_client(10002)
    run_client(10001)
    run(*docker, "stop", "--timeout", "15", cid)
    assert json.loads(run(*docker, "inspect", cid))[0]["State"]["ExitCode"] == 0
    # The stopped daemon no longer owns the test volume. Exercise changed
    # program bytes and a process interruption; the next start restores the
    # original image and verifies the same two journal contents via real peers.
    upgrade = subprocess.check_output(
        [
            *docker,
            "run",
            "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--cap-add=CHOWN",
            "--cap-add=SYS_CHROOT",
            "--cap-add=SETUID",
            "--cap-add=SETGID",
            "--security-opt=no-new-privileges",
            "--tmpfs",
            "/tmp:mode=0700",
            "--mount",
            f"type=volume,src={project}_pool,dst=/pool",
            "--entrypoint",
            "/usr/local/bin/python3.12",
            "-i",
            image,
            "-IBS",
            "/opt/prove_upgrade.py",
        ],
        input=json.dumps(starts[0]).encode(),
        env=env,
        timeout=30,
    )
    assert upgrade.startswith(b"PASS: interrupted image transition")
    for entry in starts:
        entry["resume"] = True
    run(*docker, "start", cid)
    run_client(10001)
    run(*docker, "stop", "--timeout", "15", cid)
    assert json.loads(run(*docker, "inspect", cid))[0]["State"]["ExitCode"] == 0


def prove(*, service, daemon=False):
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
    if service:
        extra = DIRECTORY / "proof-service.yaml"
        assert yaml.safe_load(extra.read_bytes()) == {
            "services": {"proof": {"command": ["--service"]}}
        }
        compose.extend(["-f", str(extra)])
    if daemon:
        extra = DIRECTORY / "proof-daemon.yaml"
        assert yaml.safe_load(extra.read_bytes()) == {
            "services": {"proof": {"build": {"target": "daemon"}, "volumes": ["link:/link"]}},
            "volumes": {"link": {}},
        }
        compose.extend(["-f", str(extra)])
    names = {"pool", "link"} if daemon else {"pool"}
    model = json.loads(run(*compose, "config", "--format", "json"))
    assert model["name"] == project
    assert model["volumes"] == {n: {"name": f"{project}_{n}"} for n in names}
    assert set(model["services"]) == {"proof"} and not model.get("networks")
    definition = model["services"]["proof"]
    assert definition["build"]["context"] == str(DIRECTORY)
    assert not definition.get("container_name")
    assert definition.get("image", project + "-proof") == project + "-proof"
    filters = ["--filter", f"label=com.docker.compose.project={project}"]

    def assert_empty():
        assert not run(*docker, "ps", "-aq", *filters)
        assert {f"{project}_{n}" for n in names}.isdisjoint(
            run(*docker, "volume", "ls", "-q").splitlines()
        )
        assert not run(*docker, "image", "ls", "-q", project + "-proof:latest")

    assert_empty()
    try:
        run(*compose, "create", "--build")
        (cid,) = run(*docker, "ps", "-aq", *filters).splitlines()
        check_created(
            json.loads(run(*docker, "inspect", cid))[0], project, service=service, daemon=daemon
        )
        if daemon:
            daemon_roundtrip(docker, run, cid, project, env)
            return
        output = run(*docker, "start", "-a", cid)
        status = json.loads(run(*docker, "inspect", cid))[0]["State"]
        assert status["Status"] == "exited" and status["ExitCode"] == 0
        if service:
            assert output.startswith(
                "PASS: two asyncio services; isolated abstract and pathname UDS;"
            )
        else:
            assert output.startswith("PASS: two stock CPython tenants; peer auth denied;")
    finally:
        run(*compose, "down", "--volumes", "--rmi", "local")
        assert_empty()
