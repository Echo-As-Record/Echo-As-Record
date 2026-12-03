"""C32 Octopus Docker topology; the opt-in live test owns only synthetic resources."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from nats.aio.client import Client
from nats.js.errors import NotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from test_provision_accounts import config, local, provision
    from test_provision_rootless import _container
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux broker provisioning")
MODE = "octopus-rootless"
NET_ID = "b" * 64


def _inventory(tmp_path, **kwargs):
    inv = config(tmp_path, **kwargs).inventory
    assert inv is not None
    return provision.HostInventory.model_validate({**inv.model_dump(), "nats_docker_mode": MODE})


def _lane(inv, subject="fixture"):
    root = provision.child_directory(inv.managed_runtime_resources_directory, subject)
    return provision.Lane(provision._plan(root / "plan.json", subject, inv), root)


def test_inventory_opt_in_and_system_plan_compatibility(tmp_path):
    octopus = _inventory(tmp_path)
    raw = octopus.model_dump(exclude={"nats_docker_mode"})
    system = provision.HostInventory.model_validate(raw)
    explicit = provision.HostInventory.model_validate({**raw, "nats_docker_mode": "system"})
    test = provision.HostInventory.model_validate({**raw, "nats_docker_mode": "rootless-nats-test"})
    assert octopus.model_dump()["nats_docker_mode"] == MODE
    assert "nats_docker_mode" not in system.model_dump()
    assert system.model_dump_json() == explicit.model_dump_json()
    assert system.fingerprint() == explicit.fingerprint()
    assert len({octopus.fingerprint(), system.fingerprint(), test.fingerprint()}) == 3
    for mode in (True, "unix:///run/docker.sock", "tcp://example.test:2375"):
        with pytest.raises(ValueError, match="nats_docker_mode"):
            provision.HostInventory.model_validate({**raw, "nats_docker_mode": mode})
    lane = _lane(system)
    with pytest.raises(provision.UnknownOutcome, match="plan mismatch"):
        provision._plan(lane.root / "plan.json", lane.plan.subject, octopus)
    local.LocalLaneBackend(octopus)
    with pytest.raises(ValueError, match="disposable NATS tests"):
        local.LocalLaneBackend(test)
    directory, backend = Mock(), Mock()
    with pytest.raises(ValueError, match="disposable NATS tests"):
        provision.reconcile_once(
            provision.HostConfig(enabled=True, inventory=test), directory, backend
        )
    assert directory.mock_calls == backend.mock_calls == []


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "client mode",
        "socket mode",
        "client link",
        "socket link",
        "wrong owner",
        "wrong daemon",
        "not rootless",
        "disposable",
        "userns",
        "replaced client",
        "replaced socket",
    ],
)
def test_target_checks_and_pins_both_files(tmp_path, monkeypatch, fault):
    home = tmp_path / "home"
    cli = home / ".local/state/ear-octopus-parallel/bin/docker"
    cli.parent.mkdir(parents=True)
    for path in (tmp_path, home, home / ".local", cli.parent.parent, cli.parent):
        path.chmod(0o700)
    (home / ".local/state").chmod(0o775)  # matches Octopus, below owner-private .local
    cli.write_bytes(b"fixture")
    cli.chmod(0o775 if fault == "client mode" else 0o755)
    runtime = tmp_path / "run"
    runtime.mkdir(mode=0o700)
    sock = runtime / "docker.sock"
    with socket.socket(socket.AF_UNIX) as server:
        fd = os.open(runtime, os.O_DIRECTORY | os.O_RDONLY)
        try:
            server.bind(f"/proc/self/fd/{fd}/docker.sock")
        finally:
            os.close(fd)
        sock.chmod(0o666 if fault == "socket mode" else 0o1660)
        if fault in {"client link", "socket link"}:
            path = cli if fault == "client link" else sock
            moved = path.rename(path.with_suffix(".original"))
            path.symlink_to(moved)
        if fault == "wrong owner":
            original_stat = os.stat

            def changed_stat(path, **kwargs):
                result = original_stat(path, **kwargs)
                if path == "docker.sock" and kwargs.get("follow_symlinks") is False:
                    return SimpleNamespace(st_mode=result.st_mode, st_uid=os.geteuid() + 1)
                return result

            monkeypatch.setattr(os, "stat", changed_stat)
        get_path = Mock(return_value=(cli, sock))
        monkeypatch.setattr(local, "_octopus_paths", get_path)
        for key in ("HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_API_VERSION"):
            monkeypatch.setenv(key, "untrusted")
        security = [] if fault == "not rootless" else ["name=rootless"]
        if fault == "userns":
            security.append("name=userns")
        labels = [local._ROOTLESS_TEST_DAEMON_LABEL] if fault == "disposable" else None
        name = "wrong" if fault == "wrong daemon" else "vm-octopus"
        reply = "\n".join(map(json.dumps, (security, labels, name)))
        command = Mock(return_value=subprocess.CompletedProcess([], 0, reply, ""))
        monkeypatch.setattr(local, "_command", command)
        if fault is None or fault.startswith("replaced "):
            target = local._broker_target(MODE)
            assert target.broker_user == "0:0"
            if fault:
                path = cli if fault == "replaced client" else sock
                orig = path.rename(path.with_suffix(".original"))
                if path == cli:
                    path.write_bytes(orig.read_bytes())
                    path.chmod(0o755)
                else:
                    fd = os.open(runtime, os.O_DIRECTORY | os.O_RDONLY)
                    try:
                        with socket.socket(socket.AF_UNIX) as replacement:
                            replacement.bind(f"/proc/self/fd/{fd}/docker.sock")
                        sock.chmod(0o1660)
                    finally:
                        os.close(fd)
                with pytest.raises(RuntimeError, match=r"pinned Octopus.*changed"):
                    local._docker("start", "fixture", target=target)
        else:
            with pytest.raises(RuntimeError, match="does not match the NATS mode"):
                local._broker_target(MODE)
        if fault in {"client mode", "socket mode", "client link", "socket link", "wrong owner"}:
            command.assert_not_called()
        else:
            command.assert_called_once()
            assert command.call_args.args[0][:6] == [
                str(cli),
                "--config",
                "/proc/self/fd",
                "--host",
                f"unix://{sock}",
                "info",
            ]
            assert command.call_args.kwargs["env"] == {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}


def test_fixed_octopus_paths_ignore_home_and_forbid_root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", "/ambient")
    monkeypatch.setattr(local.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=str(tmp_path)))
    assert local._octopus_paths(1234) == (
        tmp_path / ".local/state/ear-octopus-parallel/bin/docker",
        Path("/run/user/1234/docker.sock"),
    )
    with pytest.raises(ValueError, match="non-root"):
        local._octopus_paths(0)


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "preexisting",
        "missing pin",
        "id",
        "name",
        "labels",
        "internal",
        "bridge",
        "ipv6",
        "options",
        "foreign member",
        "lifecycle",
        "attachment",
        "wildcard",
        "running stranger",
    ],
)
def test_broker_rejects_topology_mismatches(tmp_path, monkeypatch, fault):
    inv = _inventory(tmp_path)
    lane = _lane(inv)
    name, net = local._octopus_names(lane)
    labels = local._octopus_labels(lane)
    target = local._DockerTarget(MODE, Path("/unused/docker.sock"), "0:0", (1, 2))
    broker = _container(inv, lane)
    container_id = broker["Id"]
    broker["Name"] = "/" + name
    broker["Config"]["Labels"].update(labels)
    broker["HostConfig"].update(
        NetworkMode=NET_ID,
        RestartPolicy={"Name": "no", "MaximumRetryCount": 0},
        AutoRemove=False,
    )
    broker["State"].update(Running=False, Status="created")
    endpoint = {"NetworkID": "", "EndpointID": "", "GlobalIPv6Address": ""}
    broker["NetworkSettings"]["Networks"] = {net: endpoint}
    # Keep test containers' configured and effective bindings independent.
    broker["NetworkSettings"]["Ports"] = local._broker_bindings(lane)
    network = {
        "Name": net,
        "Id": NET_ID,
        "Labels": labels.copy(),
        "Driver": "bridge",
        "Scope": "local",
        "Internal": False,
        "EnableIPv4": True,
        "EnableIPv6": False,
        "Ingress": False,
        "Attachable": False,
        "ConfigOnly": False,
        "Options": local._OCTOPUS_NETWORK_OPTIONS.copy(),
        "Containers": {},
    }
    for field, value in {
        "id": ("Id", "f" * 64),
        "name": ("Name", "other"),
        "labels": ("Labels", {}),
        "internal": ("Internal", True),
        "bridge": ("Driver", "overlay"),
        "ipv6": ("EnableIPv6", True),
        "options": ("Options", {}),
        "foreign member": ("Containers", {"other": {}}),
    }.items():
        if fault == field:
            network[value[0]] = value[1]
    if fault == "missing pin":
        root = provision.child_directory(lane.root, "nats")
        provision.write_document(root / "network.json", {"network_id": NET_ID})
    if fault == "lifecycle":
        broker["State"]["Status"] = "dead"
    if fault == "attachment":
        broker["NetworkSettings"]["Networks"]["bridge"] = {}
    if fault == "wildcard":
        broker["NetworkSettings"]["Ports"]["4222/tcp"][0]["HostIp"] = "0.0.0.0"
    monkeypatch.setattr(
        local,
        "_inspect",
        lambda ref, **kw: broker if ref == container_id or fault == "running stranger" else None,
    )
    monkeypatch.setattr(
        local,
        "_inspect_network",
        lambda ref, target: (
            network
            if (ref == NET_ID and fault != "missing pin") or fault == "preexisting"
            else None
        ),
    )

    def docker(*args, target):
        if args[:2] == ("network", "create"):
            assert args[-1] == net
            assert {f"{k}={v}" for k, v in labels.items()} <= set(args)
            return subprocess.CompletedProcess([], 0, NET_ID, "")
        if args[0] == "create":
            assert f"--network={NET_ID}" in args and "--network=bridge" not in args
            assert f"127.0.0.1:{lane.plan.nats_port}:4222" in args
            return subprocess.CompletedProcess([], 0, container_id, "")
        if args == ("stop", "--time", "3", container_id):
            assert fault == "wildcard"
            return subprocess.CompletedProcess([], 0, "", "")
        assert args == ("start", container_id)
        broker["State"].update(Running=True, Status="running")
        endpoint.update(NetworkID=NET_ID, EndpointID="c" * 64)
        network["Containers"][container_id] = {
            "Name": name,
            "EndpointID": endpoint["EndpointID"],
            "IPv6Address": "",
        }
        return subprocess.CompletedProcess([], 0, "", "")

    command = Mock(side_effect=docker)
    stream = Mock()

    async def probe(*args, **kwargs):
        stream(*args, **kwargs)

    monkeypatch.setattr(local, "_docker", command)
    monkeypatch.setattr(local, "_stream", probe)
    if fault:
        with pytest.raises(provision.UnknownOutcome):
            local._broker(inv, lane, lambda: None, target=target)
        stream.assert_not_called()
        assert not (lane.root / "broker.json").exists()
        if fault != "wildcard":
            assert not any(call.args[0] == "start" for call in command.call_args_list)
        else:
            assert command.call_args.args == ("stop", "--time", "3", container_id)
        if fault in {"preexisting", "missing pin", "running stranger"}:
            command.assert_not_called()
    else:
        local._broker(inv, lane, lambda: None, target=target)
        stream.assert_called_once()
        assert provision.read_document(lane.root / "broker.json") == {"container_id": container_id}
        assert provision.read_document(lane.root / "nats/network.json") == {"network_id": NET_ID}


def test_topology_failure_stops_before_database(tmp_path, monkeypatch):
    inv = _inventory(tmp_path)
    lane = _lane(inv)
    monkeypatch.setattr(local, "_broker_target", lambda mode: SimpleNamespace(mode=mode))
    broker = Mock(side_effect=provision.UnknownOutcome("bad topology"))
    database, services = Mock(), Mock()
    monkeypatch.setattr(local, "_broker", broker)
    monkeypatch.setattr(local, "_database", database)
    with pytest.raises(provision.UnknownOutcome, match="bad topology"):
        local.LocalLaneBackend(inv, services=services)(lane, lambda: None)
    assert database.mock_calls == services.mock_calls == []


@pytest.mark.nats
def test_live_octopus_disposable_jetstream(tmp_path, monkeypatch):
    if os.environ.get("EAR_RUN_OCTOPUS_C32_FIXTURE") != "1":
        pytest.skip("requires explicit EAR_RUN_OCTOPUS_C32_FIXTURE=1 on vm-octopus")
    target = local._broker_target(MODE)
    docker = local._docker
    image = docker("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine", target=target)
    assert image.returncode == 0  # locally cached only, never pull
    inv = _inventory(tmp_path, image=image.stdout.strip())
    lanes = [_lane(inv, subject) for subject in ("fixture-a", "fixture-b")]
    assert len({lane.plan.nats_port for lane in lanes}) == 2

    def names(lane):
        base = "ear-nats-c32fixture-" + lane.plan.claim
        return base + "-nats", base + "-net"

    def labels(lane):
        return {local._LABEL: lane.plan.claim, local._OCTOPUS_LABEL: MODE, "ear.c32.fixture": "1"}

    owned = {}
    docker_ids = {}
    for lane in lanes:
        container, network = names(lane)
        assert local._inspect(container, target=target) is None
        assert local._inspect_network(network, target) is None
        owned["container", container] = owned["network", network] = labels(lane)

    def attest(kind, name, identity):
        assert re.fullmatch(r"ear-nats-c32fixture-[a-f0-9]{24}-(nats|net)", name)
        inspect = local._inspect if kind == "container" else local._inspect_network
        resource = inspect(identity, target=target)
        assert resource is not None and resource["Id"] == identity
        if kind == "container":
            assert resource["Name"] == "/" + name
            actual = resource["Config"]["Labels"]
            actual = {k: v for k, v in actual.items() if k.startswith("ear.c32.")}
        else:
            assert resource["Name"] == name
            actual = resource["Labels"]
        assert actual == owned[kind, name]
        return inspect

    def capture(*args, target):
        key = None
        if args[0] == "create" or args[:2] == ("network", "create"):
            key = (
                ("container", args[args.index("--name") + 1])
                if args[0] == "create"
                else (
                    "network",
                    args[-1],
                )
            )
            assert key in owned and key not in docker_ids
            actual = dict(args[i + 1].split("=", 1) for i, v in enumerate(args) if v == "--label")
            assert actual == owned[key]
        elif args[0] in {"start", "stop"}:
            name = next(
                name
                for (kind, name), identity in docker_ids.items()
                if kind == "container" and identity == args[-1]
            )
            attest("container", name, args[-1])
        else:
            assert args[0] in {"container", "network"} and args[1] == "inspect"
        result = docker(*args, target=target)
        if key is not None and result.returncode == 0:
            docker_ids[key] = local._resource_id(result.stdout.strip())
        return result

    async def data(lane, *, publish=False, missing=False):
        cfg = local.relay_config(lane)
        client = Client()
        await client.connect(
            servers=list(cfg.servers),
            token=cfg.token,
            allow_reconnect=False,
            connect_timeout=2,
        )
        try:
            js = client.jetstream(timeout=2)
            topic = cfg.prefix + ".data_changed.rule.extraction"
            body = b"c32 disposable fixture"
            if publish:
                return (await js.publish(topic, body)).seq
            if missing:
                with pytest.raises(NotFoundError):
                    await js.get_last_msg(cfg.stream, topic)
                return None
            record = await js.get_last_msg(cfg.stream, topic)
            assert record.data == body
            return record.seq
        finally:
            await client.close()

    monkeypatch.setattr(local, "_octopus_names", names)
    monkeypatch.setattr(local, "_octopus_labels", labels)
    monkeypatch.setattr(local, "_docker", capture)
    try:
        for lane in lanes:
            local._broker(inv, lane, lambda: None, target=target)
            port = lane.plan.nats_port
            result = subprocess.run(
                ["ss", "-Hln", "-t", f"sport = :{port}"],
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
            assert [line.split()[3] for line in result.stdout.splitlines()] == [f"127.0.0.1:{port}"]
            disk = (lane.root / "nats/data").stat()
            assert disk.st_uid == os.geteuid() and stat.S_IMODE(disk.st_mode) == 0o700
        assert len(set(docker_ids.values())) == 4
        first, other = lanes
        sequence = asyncio.run(data(first, publish=True))
        asyncio.run(data(other, missing=True))
        receipt = provision.read_document(first.root / "broker.json")
        assert receipt == {"container_id": docker_ids["container", names(first)[0]]}
        attest("container", names(first)[0], receipt["container_id"])
        stopped = docker("stop", "--time", "3", receipt["container_id"], target=target)
        assert stopped.returncode == 0
        local._broker(inv, first, lambda: None, target=target)
        assert asyncio.run(data(first)) == sequence
    finally:
        failures = []
        for kind, name in owned:  # container before its network
            try:
                identity = docker_ids.get((kind, name))
                inspect = local._inspect if kind == "container" else local._inspect_network
                if identity is None:
                    assert inspect(name, target=target) is None  # never delete by name
                    continue
                attest(kind, name, identity)
                args = ("rm", "--force") if kind == "container" else ("rm",)
                assert docker(kind, *args, identity, target=target).returncode == 0
                assert inspect(identity, target=target) is None
            except Exception as error:
                failures.append(f"{kind} {name}: {error}")
        assert not failures, "fixture cleanup could not be attested: " + "; ".join(failures)
