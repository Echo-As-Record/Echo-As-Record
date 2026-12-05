"""Pinned Docker boundary; live rootless coverage only on a dedicated NATS test daemon."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nats.aio.client import Client

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from test_provision_accounts import config, local, provision
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux broker provisioning")


def _inventory(tmp_path, *, image="sha256:" + "a" * 64):
    cfg = config(tmp_path, image=image)
    assert cfg.inventory is not None
    return provision.HostInventory.model_validate(
        {**cfg.inventory.model_dump(), "nats_docker_mode": "rootless-nats-test"}
    )


def _lane(inventory):
    root = provision.child_directory(inventory.managed_runtime_resources_directory, "fixture")
    return provision.Lane(provision._plan(root / "plan.json", "fixture", inventory), root)


def test_rootless_is_explicit_and_not_a_managed_runtime_mode(tmp_path):
    inv = _inventory(tmp_path)
    raw = inv.model_dump()
    raw.pop("nats_docker_mode")
    default = provision.HostInventory.model_validate(raw)
    assert default.nats_docker_mode == "system"
    assert "nats_docker_mode" not in default.model_dump()
    old_payload = default.model_dump_json(exclude={"materials_policy_file"}).encode()
    assert default.fingerprint() == hashlib.sha256(old_payload + b"\0placeholder").hexdigest()
    explicit = provision.HostInventory.model_validate({**raw, "nats_docker_mode": "system"})
    assert explicit.fingerprint() == default.fingerprint() != inv.fingerprint()
    for mode in (True, "octopus-auto", "unix:///run/docker.sock", "tcp://example.test:2375"):
        with pytest.raises(ValueError, match="nats_docker_mode"):
            provision.HostInventory.model_validate({**raw, "nats_docker_mode": mode})
    with pytest.raises(ValueError, match="disposable NATS tests"):
        local.LocalLaneBackend(inv)
    directory, backend = Mock(), Mock()
    with pytest.raises(ValueError, match="disposable NATS tests"):
        provision.reconcile_once(
            provision.HostConfig(enabled=True, inventory=inv), directory, backend
        )
    assert directory.mock_calls == backend.mock_calls == []
    assert not list(inv.managed_runtime_resources_directory.iterdir())


def test_system_client_cannot_use_ambient_docker_inputs(monkeypatch):
    for key in (
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_API_VERSION",
        "HOME",
        "HTTP_PROXY",
    ):
        monkeypatch.setenv(key, "fixture")
    command = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(local, "_command", command)
    target = local._system_docker()
    assert target.broker_user == f"{os.geteuid()}:{os.getegid()}"
    local._docker("version", target=target)
    command.assert_called_once_with(
        [
            "/usr/bin/docker",
            "--config",
            "/proc/self/fd",
            "--host",
            "unix:///var/run/docker.sock",
            "version",
        ],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "root",
        "socket missing",
        "socket symlink",
        "socket mode",
        "client mode",
        "system daemon",
        "remap",
        "no label",
        "info failed",
        "replaced",
    ],
)
def test_rootless_selection_and_failure_never_fall_back(tmp_path, monkeypatch, failure):
    uid = os.geteuid() or 1000
    cli = tmp_path / "docker"
    cli.write_bytes(b"fixture")
    cli.chmod(0o777 if failure == "client mode" else 0o755)
    runtime = tmp_path / "run"
    lab = runtime / "ear-c32-nats-test"
    runtime.mkdir(mode=0o700)
    lab.mkdir(mode=0o700)
    sock = lab / "docker.sock"
    bound = lab / "other" if failure in {"socket symlink", "socket missing"} else sock
    with socket.socket(socket.AF_UNIX) as server:
        # Linux limits socket address length; /proc exposes the exact same test directory.
        fd = os.open(lab, os.O_DIRECTORY | os.O_RDONLY)
        try:
            server.bind(f"/proc/self/fd/{fd}/{bound.name}")
        finally:
            os.close(fd)
        bound.chmod(0o666 if failure == "socket mode" else 0o660)
        if failure == "socket symlink":
            sock.symlink_to(bound)
        original_lstat = Path.lstat

        def lstat(path):
            info = original_lstat(path)
            if path in {cli, sock}:
                return SimpleNamespace(
                    st_mode=info.st_mode,
                    st_uid=0 if path == cli else uid,
                    st_dev=info.st_dev,
                    st_ino=info.st_ino,
                )
            return info

        # Record both expected guards; the UID fixture is independent of who runs pytest.
        private = Mock()
        monkeypatch.setattr(local, "require_private_settings_root", private)
        monkeypatch.setattr(
            local, "Path", lambda value: runtime if value == f"/run/user/{uid}" else Path(value)
        )
        monkeypatch.setattr(local, "_DOCKER_CLI", cli)
        monkeypatch.setattr(local.os, "geteuid", lambda: 0 if failure == "root" else uid)
        monkeypatch.setattr(Path, "lstat", lstat)
        monkeypatch.setenv("DOCKER_HOST", "tcp://example.test:2375")
        options = [] if failure == "system daemon" else ["name=rootless"]
        if failure == "remap":
            options.append("name=userns,foo=bar")
        labels = [] if failure == "no label" else [local._ROOTLESS_TEST_DAEMON_LABEL]
        reply = json.dumps(options) + "\n" + json.dumps(labels) + "\n"
        command = Mock(
            return_value=subprocess.CompletedProcess([], int(failure == "info failed"), reply, "")
        )
        monkeypatch.setattr(local, "_command", command)
        if failure in {None, "replaced"}:
            target = local._broker_target("rootless-nats-test")
            assert target.socket == sock and target.broker_user == "0:0"
            if failure == "replaced":
                sock.rename(lab / "original")
                sock.touch()
                with pytest.raises(RuntimeError, match="socket changed"):
                    local._docker("start", "fixture", target=target)
        else:
            with pytest.raises(RuntimeError, match="does not match the NATS mode"):
                local._broker_target("rootless-nats-test")
        guarded = failure in {
            "root",
            "socket missing",
            "socket symlink",
            "socket mode",
            "client mode",
        }
        if guarded:
            command.assert_not_called()
        else:
            argv = command.call_args.args[0]
            assert argv[:6] == [
                str(cli),
                "--config",
                "/proc/self/fd",
                "--host",
                f"unix://{sock}",
                "info",
            ]
            assert command.call_count == 1 and "DOCKER_HOST" not in command.call_args.kwargs["env"]
        assert [call.args[0] for call in private.call_args_list] == (
            [] if failure == "root" else [runtime, lab]
        )


def _container(inv, lane):
    root = lane.root / "nats"
    return {
        "Id": "a" * 64,
        "Image": inv.nats_image,
        "Config": {
            "Entrypoint": ["nats-server"],
            "Cmd": ["-c", "/lane-nats.conf"],
            "User": "0:0",
            "Labels": {local._LABEL: lane.plan.claim},
        },
        "HostConfig": {
            "Privileged": False,
            "UsernsMode": "",
            "CapAdd": None,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "ReadonlyRootfs": True,
            "NetworkMode": "bridge",
            "PublishAllPorts": False,
            "PortBindings": local._broker_bindings(lane),
        },
        "NetworkSettings": {"Networks": {"bridge": {}}, "Ports": local._broker_bindings(lane)},
        "State": {"Running": True},
        "Mounts": [
            {
                "Type": "bind",
                "Source": str(root / "server.conf"),
                "Destination": "/lane-nats.conf",
                "RW": False,
            },
            {"Type": "bind", "Source": str(root / "data"), "Destination": "/jetstream", "RW": True},
        ],
    }


@pytest.mark.parametrize(
    "failure", [None, "user", "pub-ip", "other-net", "config-rw", "data-permissions", "lost-data"]
)
def test_rootless_broker_never_uses_unverified_container_or_data(tmp_path, monkeypatch, failure):
    inv = _inventory(tmp_path)
    lane = _lane(inv)
    target = local._DockerTarget("rootless-nats-test", Path("/unused/docker.sock"), "0:0", (1, 2))
    current = _container(inv, lane)
    root = lane.root / "nats"
    if failure == "user":
        current["Config"]["User"] = "1000:1000"
    elif failure == "pub-ip":
        current["NetworkSettings"]["Ports"]["4222/tcp"][0]["HostIp"] = "0.0.0.0"
    elif failure == "other-net":
        current["NetworkSettings"]["Networks"]["unexpected"] = {}
    elif failure == "config-rw":
        current["Mounts"][0]["RW"] = True
    elif failure == "data-permissions":
        root.mkdir(mode=0o700)
        (root / "data").mkdir(mode=0o755)
        (root / "data").chmod(0o755)  # Preserve this invalid mode even under umask 077.
    elif failure == "lost-data":
        root.mkdir(mode=0o700)
        (root / "data").mkdir(mode=0o700)
        provision.write_document(lane.root / "broker.json", {"container_id": current["Id"]})
    inspect = Mock(side_effect=[None, current])
    docker = Mock()
    stream = Mock()

    async def send(cfg, *, may_create, consumer):
        stream(cfg, may_create, consumer)
        assert cfg.servers == (f"nats://127.0.0.1:{lane.plan.nats_port}",)
        assert may_create and consumer is None

    monkeypatch.setattr(local, "_inspect", inspect)
    monkeypatch.setattr(local, "_docker", docker)
    monkeypatch.setattr(local, "_stream", send)
    if failure:
        with pytest.raises((ValueError, provision.UnknownOutcome)):
            local._broker(inv, lane, lambda: None, target=target)
        stream.assert_not_called()
    else:
        local._broker(inv, lane, lambda: None, target=target)
        assert provision.read_document(lane.root / "broker.json") == {"container_id": current["Id"]}
        assert stat.S_IMODE((root / "server.conf").stat().st_mode) == 0o600
        assert stat.S_IMODE((root / "data").stat().st_mode) == 0o700
        assert (root / "data").stat().st_uid == os.geteuid()
        stream.assert_called_once()
    if failure in {"data-permissions", "lost-data"}:
        inspect.assert_not_called()
        docker.assert_not_called()
    else:
        args = docker.call_args.args
        assert args[0] == "create" and docker.call_count == 1
        assert docker.call_args.kwargs == {"target": target}
        assert args[args.index("--user") + 1] == "0:0"
        assert "--pull=never" in args and inv.nats_image in args
        assert f"127.0.0.1:{lane.plan.nats_port}:4222" in args


@pytest.mark.nats
def test_real_disposable_rootless_nats_storage_and_restart(tmp_path):
    # No daemon is started by the test. Set only for a dedicated rootless lab with
    # the fixed socket/daemon label and a preloaded nats:2.11-alpine image.
    if os.environ.get("EAR_RUN_ROOTLESS_NATS_TESTS") != "1":
        pytest.skip("requires EAR_RUN_ROOTLESS_NATS_TESTS=1 and a dedicated rootless daemon")
    target = local._broker_target("rootless-nats-test")
    image = local._docker(
        "image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine", target=target
    )
    assert image.returncode == 0
    inv = _inventory(tmp_path, image=image.stdout.strip())
    lane = _lane(inv)
    cfg = local.relay_config(lane)
    name = lane.plan.name + "_nats"
    assert local._inspect(name, target=target) is None

    async def data(*, publish=False):
        client = Client()
        await client.connect(
            servers=list(cfg.servers), token=cfg.token, allow_reconnect=False, connect_timeout=2
        )
        try:
            js = client.jetstream(timeout=2)
            subject = cfg.prefix + ".data_changed.rule.extraction"
            if publish:
                return (await js.publish(subject, b"c32 disposable fixture")).seq
            message = await js.get_last_msg(cfg.stream, subject)
            assert message.data == b"c32 disposable fixture"
            return message.seq
        finally:
            await client.close()

    try:
        local._broker(inv, lane, lambda: None, target=target)
        receipt = provision.read_document(lane.root / "broker.json")
        assert receipt is not None
        sequence = asyncio.run(data(publish=True))
        assert stat.S_IMODE((lane.root / "nats" / "data").stat().st_mode) == 0o700
        assert (lane.root / "nats" / "data").stat().st_uid == os.geteuid()
        assert (
            local._docker("stop", "--time", "3", receipt["container_id"], target=target).returncode
            == 0
        )
        local._broker(inv, lane, lambda: None, target=target)
        assert provision.read_document(lane.root / "broker.json") == receipt
        assert asyncio.run(data()) == sequence
    finally:
        current = local._inspect(name, target=target)
        if current is not None:
            assert current["Config"]["Labels"][local._LABEL] == lane.plan.claim
            assert local._docker("rm", "--force", current["Id"], target=target).returncode == 0
