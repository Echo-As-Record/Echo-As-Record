"""Synthetic production assembly and real temporary flocks; no Docker/services/GPU.

Only transports, host proc metadata and mapped-owner metadata are substituted.
Assembly/selectors, clients, Runtime, FairSlot and smoke-lock syscalls stay real.
The recording children speak the stock protocols against an empty synthetic spool;
they are not recognition workers or evidence of namespace/deployment acceptance.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import traceback
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import clean_network_guard
    import managed_runtime as runtime
    import octopus_mapped_runtime as m
    import recording_slot
    from fair_slot import Binding, FairSlot, Readiness, SlotBusy, SlotStateError, Snapshot
    from managed_directory_client import ManagedDirectoryClient
    from mapped_layout_client import MappedLayoutClient
    from octopus_mapped_backend import OctopusMappedBackend
    from test_mapped_runtime import env as env
    from test_mapped_runtime import split as split
    from test_mapped_runtime import wiring as wiring
    from test_provision_layout_backend import C
    from test_retained_mounts import role_binds
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux mapped assembly/flocks")
SECRET = "synthetic-secret-must-not-escape"
ERROR = "octopus mapped assembly unavailable"


@pytest.fixture(autouse=True)
def no_live_transports(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("attempted real Docker/service/namespace operation")

    monkeypatch.setattr(m.local, "_docker", forbidden)
    monkeypatch.setattr(m.local, "_broker_target", forbidden)
    monkeypatch.setattr(m.local, "_command", forbidden)
    monkeypatch.setattr(m, "_helper_exchange", forbidden)
    monkeypatch.setattr(m.launch, "launch", forbidden)
    monkeypatch.setattr(m.launch.Linux, "__init__", forbidden)
    # Module-private facades: never patch pytest's/global os, signal or pathlib.
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(
        clean_network_guard, "subprocess", SimpleNamespace(run=forbidden, DEVNULL=-3)
    )


def host_owner(info, **changes):
    # Preserve actual mode, links, inode, size and nanosecond timestamps.
    fields = {name: getattr(info, name) for name in dir(info) if name.startswith("st_")}
    return SimpleNamespace(**(fields | {"st_uid": 1000, "st_gid": 1000} | changes))


@pytest.fixture
def production(tmp_path, monkeypatch):
    """Complete six-selector assembly, six API directory binds, two static homes."""
    root = tmp_path / "synthetic"
    host = root / "host"
    mapped = root / "mapped"
    host.mkdir(parents=True, mode=0o700)
    mapped.mkdir(mode=0o700)
    for name in ("directory", "registry", "resources", "policy", "api-config"):
        (mapped / name).mkdir(mode=0o700)
    sockets = root / "storage-sockets"
    sockets.mkdir(mode=0o710)
    sockets.chmod(0o710)  # Exact bind metadata must not depend on the caller's umask.
    bundle = root / "rootfs"
    bundle.mkdir(mode=0o755)
    bundle.chmod(0o755)
    bundle_info = bundle.stat()
    real_fstat = os.fstat

    def fstat(fd):
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == (bundle_info.st_dev, bundle_info.st_ino):
            return host_owner(info)
        return info

    # Only this synthetic rootfs's owner and ApiView's process identity are mapped.
    monkeypatch.setattr(m.os, "fstat", fstat)
    monkeypatch.setattr(m.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(m.os, "getegid", lambda: 1000)
    # Exercise real local flocks/inodes in CI even when the test UID differs
    # from the installation's host UID (1000). Production has no UID override.
    monkeypatch.setattr(m.offline_lock, "_HOST", os.geteuid())
    fresh_pin = m.offline_lock.initialize_fresh_lock(host)
    monkeypatch.setattr(m.fresh_docker_target, "_HOST", os.geteuid())
    client, sock = host / "docker-client-fixture", host / "selected-daemon.sock"
    client.write_bytes(b"never execute this fixture")
    client.chmod(0o700)
    with socket.socket(socket.AF_UNIX) as listener:
        fd = os.open(host, os.O_DIRECTORY | os.O_RDONLY)
        try:
            listener.bind(f"/proc/self/fd/{fd}/{sock.name}")
        finally:
            os.close(fd)
    sock.chmod(0o600)
    target_pin = m.fresh_docker_target.capture_fresh_docker(client, sock, "fixture-host")
    control = host / "lanes"
    control.mkdir(mode=0o700)
    inv = m.HostInventory(
        account_directory_file=mapped / "directory/accounts.json",
        managed_runtime_directory=mapped / "registry",
        managed_runtime_resources_directory=control,
        policy_root=mapped / "policy",
        public_origin="http://127.0.0.1:18186",
        postgres_admin_dsn="synthetic-never-connect",
        nats_image="sha256:" + "a" * 64,
        approved_model_base_urls=("https://models.example.test/v1",),
        recording={
            "adapter_version": "ear-native/0.1.0+synthetic",
            "launcher_argv": (sys.executable,),
            "ffmpeg_path": sys.executable,
            "ffprobe_path": sys.executable,
        },
        nats_docker_mode="octopus-rootless",
        storage_socket_root=sockets,
        api_host_uid=110000,
    )
    static = [
        {"subject": "static-alpha", "public_origin": inv.public_origin},
        {"subject": "static-beta", "public_origin": inv.public_origin},
    ]
    config_path = mapped / "api-config/api.json"
    raw = json.dumps({"mode": "production", "accounts": static}).encode()
    config_path.write_bytes(raw)
    config_path.chmod(0o600)
    binds = []
    for name in ("directory", "registry", "resources", "policy", "api-config", "storage-sockets"):
        source = sockets if name == "storage-sockets" else mapped / name
        i = source.stat()
        uid = 1000 if name == "storage-sockets" else 110000
        binds.append(
            m.ApiBind(
                source=source,
                target="/ear-c32/" + name,
                device=i.st_dev,
                inode=i.st_ino,
                uid=uid,
                gid=uid,
                mode=i.st_mode,
                read_only=name in {"api-config", "storage-sockets"},
            )
        )
    smoke_path = root / "smoke.lock"
    smoke_path.write_bytes(b"")
    smoke_path.chmod(0o600)
    i = smoke_path.stat()
    binding = m.BindingConfig(
        version=1,
        api_container_id="b" * 64,
        api_image_id="sha256:" + "c" * 64,
        api_executable="/usr/bin/python3",
        api_argv=("-m", "ear_api.cli", "serve-multiuser", "--config", m._CONFIG),
        api_python="/usr/bin/python3",
        api_config_sha256=hashlib.sha256(raw).hexdigest(),
        api_binds=tuple(binds),
        resource_root=mapped / "resources",
        smoke_device=i.st_dev,
        smoke_inode=i.st_ino,
    )
    by_target = {b.target: b for b in binds}
    directory = m.launch.LaunchSpec(
        "directory",
        None,
        (),
        "/opt/ear-c32/managed_directory_worker.py",
        ("/ear-c32/directory/accounts.json",),
        (by_target["/ear-c32/directory"].directory_bind(read_only=False),),
    )
    layouts = tuple(
        m.launch.LaunchSpec(
            "layout",
            None,
            (op, m._CONFIG),
            "/opt/ear-c32/mapped_lane_layout.py",
            (op, m._CONFIG),
            tuple(
                b.directory_bind(
                    read_only=b.target
                    not in {
                        "/ear-c32/directory",
                        "/ear-c32/registry",
                        "/ear-c32/resources",
                    }
                )
                for b in binds
            ),
        )
        for op in ("prepare", "verify", "publish")
    )
    services = tuple(
        m.launch.LaunchSpec(
            op,
            None,
            (),
            "/opt/ear-c32/octopus_mapped_worker.py",
            (),
            tuple(
                by_target[target].directory_bind(
                    read_only=name != "resources" or op != "service_prepare",
                )
                for name, target in m._TARGETS.items()
            ),
        )
        for op in ("service_prepare", "service_verify")
    )
    assembly = m.launch.AssemblyConfig(
        1,
        sys.executable,
        str(Path(m.launch.__file__).resolve()),
        str(bundle),
        m.launch.InodePin.capture(host_owner(bundle_info), immutable=True),
        "/usr/bin/python3",
        7,
        11,
        True,
        True,
        (directory, *layouts, *services),
    )
    path = root / "assembly.json"
    path.write_text(json.dumps(asdict(assembly)))
    path.chmod(0o600)

    def protected(value, **kwargs):
        assert Path(value) == path
        return path.read_bytes()

    # /tmp ancestors intentionally aren't production-protected. Decode the real
    # synthetic bytes; do not replace load_assembly, validation or selectors.
    monkeypatch.setattr(m.launch, "_protected_bytes", protected)
    return SimpleNamespace(
        inventory=inv,
        binding=binding,
        fresh_binding=m.BindingConfig.model_validate(
            {
                **binding.model_dump(mode="json"),
                "installation_mode": "fresh",
                "version": 2,
                "fresh_docker": target_pin,
                **fresh_pin,
            }
        ),
        assembly=assembly,
        path=path,
        config_path=config_path,
        static=static,
        smoke_path=smoke_path,
    )


@pytest.mark.parametrize(
    "case",
    [
        "extra",
        "bool-version",
        "relative",
        "dotdot",
        "duplicate-target",
        "duplicate-source",
        "uid-map",
        "gid-map",
        "mapped-mode",
        "file-bind",
        "bool-inode",
        "duplicate-config",
        "wrong-config",
        "missing-config-arg",
        "nul-argv",
    ],
)
def test_binding_strictly_rejects_bad_paths_maps_and_argv(production, case):
    data = production.binding.model_dump(mode="json")
    if case == "extra":
        data["unreviewed"] = SECRET
    elif case == "bool-version":
        data["version"] = True
    elif case in {"relative", "dotdot"}:
        data["api_python"] = "relative/python" if case == "relative" else "/usr/../bin/python"
    elif case.startswith("duplicate-") and case != "duplicate-config":
        key = case.removeprefix("duplicate-")
        data["api_binds"][1][key] = data["api_binds"][0][key]
    elif case in {"uid-map", "gid-map", "mapped-mode", "file-bind", "bool-inode"}:
        key, value = {
            "uid-map": ("uid", 10001),
            "gid-map": ("gid", 1000),
            "mapped-mode": ("mode", stat.S_IFDIR | 0o755),
            "file-bind": ("mode", stat.S_IFREG | 0o600),
            "bool-inode": ("inode", True),
        }[case]
        data["api_binds"][0][key] = value
    else:
        data["api_argv"] = {
            "duplicate-config": ["serve-multiuser", "--config", m._CONFIG, "--config", m._CONFIG],
            "wrong-config": ["serve-multiuser", "--config", "/other/api.json"],
            "missing-config-arg": ["serve-multiuser", "--config"],
            "nul-argv": ["serve-multiuser", "--config", m._CONFIG, "bad\0arg"],
        }[case]
    with pytest.raises(ValidationError) as caught:
        m.BindingConfig.model_validate(data)
    assert SECRET not in str(caught.value)


def test_binding_rejects_noncanonical_source_before_path_coercion(production):
    data = production.binding.model_dump(mode="json")
    data["api_binds"][0]["source"] += "/./"
    with pytest.raises(ValidationError):
        m.BindingConfig.model_validate(data)


def test_api_config_writable_bind_is_rejected(production):
    p = production
    binds = tuple(
        b.model_copy(update={"read_only": False}) if b.target == "/ear-c32/api-config" else b
        for b in p.binding.api_binds
    )
    with pytest.raises(ValueError, match=f"^{ERROR}$"):
        m.ApiView(p.inventory, p.binding.model_copy(update={"api_binds": binds}), p.path)


def test_fresh_purge_selector_has_no_device_socket_or_directory_write(production, monkeypatch):
    p = production
    monkeypatch.setattr(m, "_LEGACY_CLEAN", p.path.parent)
    view = m.ApiView(p.inventory, p.binding, p.path)
    old = p.assembly.select("layout", extra_argv=("verify", m._CONFIG))
    op = ("purge", m._CONFIG)
    # The live API may need its device-exchange mount. Layout helpers do not.
    original = p.binding.api_binds[0]
    api_run = original.model_copy(
        update={
            "source": original.source.with_name("api-run"),
            "target": "/ear-c32/api-run",
            "inode": original.inode + 10000,
        }
    )
    view.binding = p.binding.model_copy(
        update={"installation_mode": "fresh", "api_binds": (*p.binding.api_binds, api_run)}
    )
    writable = {"/ear-c32/resources", "/ear-c32/registry", "/ear-c32/policy"}
    spec = replace(
        old,
        extra_argv=op,
        arguments=op,
        binds=tuple(replace(b, read_only=b.target not in writable) for b in old.binds),
    )
    view._validate_assembly(replace(p.assembly, launches=(*p.assembly.launches, spec)))
    with pytest.raises(ValueError):
        m.ApiView(p.inventory, p.fresh_binding, p.path)._validate_assembly(
            replace(p.assembly, launches=(*p.assembly.launches, spec))
        )
    for unsafe in (
        replace(spec, binds=(*spec.binds, api_run.directory_bind(read_only=True))),
        replace(
            spec,
            binds=tuple(
                replace(b, read_only=False) if b.target == "/ear-c32/directory" else b
                for b in spec.binds
            ),
        ),
    ):
        with pytest.raises(ValueError):
            view._validate_assembly(replace(p.assembly, launches=(*p.assembly.launches, unsafe)))
    with pytest.raises(ValueError):
        extra = replace(old, binds=(*old.binds, api_run.directory_bind(read_only=True)))
        view._validate_assembly(
            replace(
                p.assembly,
                launches=(*(extra if s == old else s for s in p.assembly.launches), spec),
            )
        )


def test_binding_rejects_control_character_argv(production):
    data = production.binding.model_dump(mode="json")
    data["api_argv"].append("line\nbreak")
    with pytest.raises(ValidationError):
        m.BindingConfig.model_validate(data)


def test_complete_assembly_uses_atomic_config_directory_and_preserves_static_metadata(production):
    p = production
    assert m.launch.load_assembly(p.path) == p.assembly
    view = m.ApiView(p.inventory, p.binding, p.path)
    view._validate_assembly(p.assembly)
    assert len(p.assembly.launches) == 6
    assert len(p.static) == 2
    assert json.loads(p.config_path.read_bytes())["accounts"] == p.static
    for op in ("prepare", "verify", "publish"):
        binds = {
            b.target: b
            for b in p.assembly.select(
                "layout",
                extra_argv=(op, m._CONFIG),
            ).binds
        }
        config = binds["/ear-c32/api-config"]
        assert config.source == str(p.config_path.parent) and config.read_only
        assert all(b.source != str(p.config_path) for b in binds.values())
    assert p.binding.api_config_sha256 == hashlib.sha256(p.config_path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "case", ["directory-argv", "layout-rw-policy", "service-rw", "extra-selector"]
)
def test_assembly_rejects_semantic_wiring_drift(production, case):
    p = production
    view = m.ApiView(p.inventory, p.binding, p.path)
    launches = list(p.assembly.launches)
    if case == "directory-argv":
        launches[0] = replace(launches[0], arguments=("/ear-c32/directory/other.json",))
    elif case == "layout-rw-policy":
        spec = launches[1]
        launches[1] = replace(
            spec,
            binds=tuple(
                replace(b, read_only=False) if b.target == "/ear-c32/policy" else b
                for b in spec.binds
            ),
        )
    elif case == "service-rw":
        spec = launches[-1]
        launches[-1] = replace(
            spec, binds=(replace(spec.binds[0], read_only=False), *spec.binds[1:])
        )
    else:
        launches.append(replace(launches[0], subject="unreviewed"))
    with pytest.raises(ValueError, match=ERROR):
        view._validate_assembly(replace(p.assembly, launches=tuple(launches)))


@pytest.fixture
def api(production, tmp_path, monkeypatch):
    p = production
    proc = tmp_path / "fake-proc"
    process = proc / "4242"
    process.mkdir(parents=True)
    fields = {
        "Uid": "110000 110000 110000 110000",
        "Gid": "110000 110000 110000 110000",
        "Groups": "",
        "NoNewPrivs": "1",
        **dict.fromkeys(("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"), "0"),
    }
    for name in ("uid_map", "gid_map"):
        (process / name).write_text("0 1000 1\n1 100000 65536\n")
    (process / "status").write_text("\n".join(f"{k}: {v}" for k, v in fields.items()))
    (proc / "net").mkdir()
    for name in ("tcp", "tcp6"):
        (proc / "net" / name).write_text("header\n0: 0100007F:470A 00000000:0000 0A rest\n")

    def paths(*args):
        path = Path(*args)
        return proc / path.relative_to("/proc") if path.is_relative_to("/proc") else path

    monkeypatch.setattr(m, "Path", paths)
    monkeypatch.setattr(m.launch, "Path", paths)
    monkeypatch.setattr(m.launch, "_namespace", lambda name: (7, 11))
    original_open = m.launch._open_chain

    @contextmanager
    def bundle_open(path, **kwargs):
        assert path == p.assembly.rootfs and kwargs == {"protected": True}
        with original_open(path) as fd:
            yield fd

    monkeypatch.setattr(m.launch, "_open_chain", bundle_open)
    metadata = {
        (b.device, b.inode): SimpleNamespace(
            st_dev=b.device,
            st_ino=b.inode,
            st_uid=b.uid,
            st_gid=b.gid,
            st_mode=b.mode,
        )
        for b in p.binding.api_binds
    }
    real_fstat = m.os.fstat

    def fstat(fd):
        i = real_fstat(fd)
        return metadata.get((i.st_dev, i.st_ino), i)

    monkeypatch.setattr(m.os, "fstat", fstat)
    inspected = {
        "id": p.binding.api_container_id,
        "image": p.binding.api_image_id,
        "path": p.binding.api_executable,
        "args": list(p.binding.api_argv),
        "state": {
            "Running": True,
            "Restarting": False,
            "Pid": 4242,
            "StartedAt": "2026-12-03T00:00:00.123456789Z",
        },
        "user": "10001:10001",
        "readonly": True,
        "drop": ["ALL"],
        "add": [],
        "security": ["no-new-privileges:true"],
        "groups": [],
        "privileged": False,
        "mounts": [
            dict(
                Type="bind",
                Source=str(b.source),
                Destination=b.target,
                Propagation="rprivate",
                RW=not b.read_only,
            )
            for b in p.binding.api_binds
        ],
    }
    inspected["network"] = "none"
    inspected["ports"] = {}
    info = dict(
        version=1,
        config_sha256=p.binding.api_config_sha256,
        mode="production",
        managed_accounts_only=False,
        static_accounts=len(p.static),
        static_subjects=sorted(a["subject"] for a in p.static),
        origins=[p.inventory.public_origin],
        bases=list(p.inventory.approved_model_base_urls),
        directory="/ear-c32/directory/accounts.json",
        registry="/ear-c32/registry",
        resources="/ear-c32/resources",
        policy="/ear-c32/policy",
        storage_socket="/ear-c32/storage-sockets",
        pins={
            b.target: [
                b.device,
                b.inode,
                0 if b.uid == 1000 else 10001,
                0 if b.gid == 1000 else 10001,
                b.mode,
            ]
            for b in p.binding.api_binds
        },
    )
    state = SimpleNamespace(
        inspect=inspected,
        info=info,
        metadata=metadata,
        proc=proc,
        calls=[],
        probe_code=0,
        inspect_code=0,
        after=None,
        secret=SECRET,
    )
    target = SimpleNamespace(client=m._DOCKER, socket=m._SOCKET)
    pin = p.fresh_binding.fresh_docker
    fresh_target = m.local._DockerTarget(
        "octopus-rootless",
        Path(pin.socket),
        "0:0",
        pin.socket_identity,
        Path(pin.client),
        pin.client_identity,
        fresh=True,
    )

    def choose(mode, **kwargs):
        assert mode == "octopus-rootless"
        if not kwargs:
            return target
        assert kwargs == {"fresh": pin.model_dump(mode="json")}
        return fresh_target

    broker = Mock(side_effect=choose)
    monkeypatch.setattr(m.local, "_broker_target", broker)

    def docker(*args, target):
        assert (target.client, target.socket) == (
            (Path(pin.client), Path(pin.socket))
            if p.binding.version == 2
            else (m._DOCKER, m._SOCKET)
        )
        state.calls.append(args)
        if args[:2] == ("container", "inspect"):
            assert args == (
                "container",
                "inspect",
                "--format",
                m._INSPECT,
                p.binding.api_container_id,
            )
            assert ".Config.Env" not in args[3] and "{{json .Config}}" not in args[3]
            values = (
                state.after if len(state.calls) > 1 and state.after is not None else state.inspect
            )
            return subprocess.CompletedProcess(
                args,
                state.inspect_code,
                "\n".join(json.dumps(v) for v in values.values()),
                state.secret,
            )
        assert args == (
            "exec",
            "--user",
            "10001:10001",
            p.binding.api_container_id,
            p.binding.api_python,
            "-I",
            "-B",
            "-c",
            m._API_PROBE,
            m._CONFIG,
            json.dumps([b.target for b in p.binding.api_binds], separators=(",", ":")),
            str(m._started_ns(state.inspect["state"]["StartedAt"])),
        )
        return subprocess.CompletedProcess(
            args, state.probe_code, json.dumps(state.info), state.secret
        )

    monkeypatch.setattr(m.local, "_docker", docker)
    state.view = m.ApiView(p.inventory, p.binding, p.path)
    state.broker = broker
    return state


@pytest.mark.parametrize("field", ["st_uid", "st_gid"])
def test_api_refuses_wrong_rootfs_owner(production, api, monkeypatch, field):
    real_fstat = m.os.fstat
    pin = production.assembly.rootfs_pin

    def wrong_owner(fd):
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == (pin.dev, pin.ino):
            return host_owner(info, **{field: 110000})
        return info

    monkeypatch.setattr(m.os, "fstat", wrong_owner)
    with pytest.raises(ValueError, match=ERROR):
        api.view()
    assert not api.calls


def test_api_attests_selective_inspect_metadata_and_fake_host_proc(production, api, capfd):
    before = production.config_path.read_bytes()
    assert api.view() is None
    assert [a[:2] for a in api.calls] == [
        ("container", "inspect"),
        ("exec", "--user"),
        ("container", "inspect"),
    ]
    api.broker.assert_called_once_with("octopus-rootless")
    assert production.config_path.read_bytes() == before
    assert api.info["static_accounts"] == 2 and capfd.readouterr() == ("", "")


@pytest.mark.parametrize("groups", ["", "110000", "110000 110000"])
def test_api_primary_group_is_strictly_equivalent(api, groups):
    path = api.proc / "4242/status"
    path.write_text(path.read_text().replace("Groups: ", "Groups: " + groups))
    assert api.view() is None


@pytest.mark.parametrize("groups", ["1000", "10001", "110001", "110000 1000", "110000 110001"])
def test_api_foreignGroup_rejected(api, groups, capfd):
    path = api.proc / "4242/status"
    path.write_text(path.read_text().replace("Groups: ", "Groups: " + groups))
    with pytest.raises(ValueError, match=ERROR):
        api.view()
    assert not any(a[0] == "exec" for a in api.calls)
    assert capfd.readouterr() == ("", "")


def test_api_explicit_group_add_still_rejected(api):
    api.inspect["groups"] = ["10001"]
    with pytest.raises(ValueError, match=ERROR):
        api.view()


@pytest.mark.parametrize(
    "case",
    [
        "uid-map",
        "gid-map",
        "saved-uid",
        "host-cap",
        "host-group",
        "id",
        "image",
        "bind",
        "inode",
        "config-hash",
        "static-count",
        "daemon-probe",
        "implied-privilege",
        "host-control",
        "tcp-daemon",
        "changed-inspect",
        "secret-metadata",
        "oversized",
    ],
)
@pytest.mark.parametrize("installation_mode", ["existing", "fresh"])
def test_api_rejects_drift_without_secret_output(production, api, capfd, case, installation_mode):
    p = production
    if installation_mode == "fresh":
        p.binding = p.fresh_binding
        api.info.update(static_accounts=0, static_subjects=[], managed_accounts_only=True)
        api.view = m.ApiView(p.inventory, p.binding, p.path)
    if case in {"uid-map", "gid-map"}:
        (api.proc / "4242" / case.replace("-", "_")).write_text("0 1000 65536\n")
    elif case in {"saved-uid", "host-cap", "host-group"}:
        path = api.proc / "4242/status"
        old, new = {
            "saved-uid": ("Uid: 110000 110000 110000 110000", "Uid: 110000 110000 1000 110000"),
            "host-cap": ("CapBnd: 0", "CapBnd: 1"),
            "host-group": ("Groups: ", "Groups: 1000"),
        }[case]
        path.write_text(path.read_text().replace(old, new))
    elif case in {"id", "image"}:
        api.inspect[case] = SECRET
    elif case == "bind":
        api.inspect["mounts"][0]["RW"] = False
    elif case == "inode":
        b = p.binding.api_binds[0]
        api.metadata[(b.device, b.inode)].st_ino += 1
    elif case == "config-hash":
        api.info["config_sha256"] = "d" * 64
    elif case == "static-count":
        api.info["static_accounts"] = 1
    elif case == "daemon-probe":
        api.probe_code = 1
    elif case == "implied-privilege":
        api.inspect["add"] = ["DAC_OVERRIDE"]
    elif case == "host-control":
        api.inspect["mounts"][0]["Source"] = str(
            p.inventory.managed_runtime_resources_directory.parent
        )
    elif case == "tcp-daemon":
        (api.proc / "net/tcp6").write_text("header\n0: 00000000:0948 00000000:0000 0A rest\n")
    elif case == "changed-inspect":
        api.after = deepcopy(api.inspect)
        api.after["state"]["Pid"] += 1
    elif case == "secret-metadata":
        api.info["credentials"] = SECRET
    else:
        api.info["credentials"] = SECRET * 1000
    with pytest.raises(ValueError, match=f"^{ERROR}$") as caught:
        api.view()
    assert caught.value.__suppress_context__
    assert SECRET not in "".join(traceback.format_exception(caught.value))
    assert capfd.readouterr() == ("", "")
    if case not in {
        "config-hash",
        "static-count",
        "daemon-probe",
        "secret-metadata",
        "changed-inspect",
        "oversized",
    }:
        assert not any(a[0] == "exec" for a in api.calls)


@pytest.mark.parametrize(
    "case",
    [
        "safe",
        "daemon-access",
        "primary-group",
        "foreignGroup",
        "primary-plus-foreignGroup",
        "hostGroup",
        "atomic-config-race",
        "config-after-start",
        "config-stat-race",
    ],
)
@pytest.mark.parametrize("installation_mode", ["existing", "fresh"])
def test_actual_metadata_probe_binds_snapshot_and_enforces_daemon_inaccessibility(
    production, monkeypatch, capsys, case, installation_mode
):
    daemon_access = case == "daemon-access"
    p = production
    fresh = installation_mode == "fresh"
    if fresh:
        p.config_path.write_text(json.dumps({"mode": "production", "accounts": []}))
        p.binding = p.fresh_binding.model_copy(
            update={
                "api_config_sha256": hashlib.sha256(p.config_path.read_bytes()).hexdigest(),
            }
        )
    b = p.binding
    fields = {
        "NoNewPrivs": "1",
        **dict.fromkeys(
            ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh"),
            "0",
        ),
    }
    settings = SimpleNamespace(
        mode="production",
        managed_accounts_only=fresh,
        presentation_settings=lambda: SimpleNamespace(public_origin=p.inventory.public_origin),
        accounts=[SimpleNamespace(**a) for a in p.static],
        approved_model_base_urls=p.inventory.approved_model_base_urls,
        account_directory_file="/ear-c32/directory/accounts.json",
        managed_runtime_directory="/ear-c32/registry",
        managed_runtime_resources_directory="/ear-c32/resources",
        account_module_settings_directory="/ear-c32/policy",
        managed_storage_socket_directory="/ear-c32/storage-sockets",
    )

    @contextmanager
    def locked(*, write):
        assert write is False
        yield 17

    def store(path, size, code, *, trusted_parents):
        assert str(path) == m._CONFIG and trusted_parents and size == 1048576
        return SimpleNamespace(locked=locked, read=lambda fd: p.config_path.read_bytes())

    config_stat = p.config_path.stat()
    started_ns = config_stat.st_ctime_ns
    if case == "config-after-start":
        started_ns -= 1
    stat_calls = []

    class ProbePath(type(Path())):
        def stat(self, *args, **kwargs):
            assert str(self) == m._CONFIG
            stat_calls.append(str(self))
            keys = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            values = {key: getattr(config_stat, key) for key in keys}
            if case == "config-stat-race" and len(stat_calls) == 2:
                values["st_ino"] += 1
            return SimpleNamespace(**values)

        def read_text(self, *args, **kwargs):
            assert str(self) == "/proc/self/status"
            return "\n".join(f"{k}: {v}" for k, v in fields.items())

    loaded = []

    def load_config(raw, *, authority):
        assert authority is False
        if case == "atomic-config-race":
            replacement = p.config_path.with_name("replacement.json")
            replacement.write_text(
                json.dumps(
                    {
                        "mode": "production",
                        "accounts": [
                            {
                                "subject": "replacement-alpha",
                                "public_origin": p.inventory.public_origin,
                            },
                            {
                                "subject": "replacement-beta",
                                "public_origin": p.inventory.public_origin,
                            },
                        ],
                    }
                )
            )
            replacement.chmod(0o600)
            os.replace(replacement, p.config_path)
        loaded.append(raw)
        data = json.loads(raw)
        settings.accounts = [
            SimpleNamespace(**a, bindings=[SimpleNamespace(subject=a["subject"], role="user")])
            for a in data["accounts"]
        ]
        return data

    accesses = []

    def access(path, mode):
        accesses.append(path)
        return daemon_access

    fake_os = SimpleNamespace(
        **(
            vars(os)
            | {
                "getresuid": lambda: (10001,) * 3,
                "getresgid": lambda: (10001,) * 3,
                "getgroups": lambda: {
                    "primary-group": [10001],
                    "foreignGroup": [10002],
                    "primary-plus-foreignGroup": [10001, 10002],
                    "hostGroup": [1000],
                }.get(case, []),
                "access": access,
                "stat": lambda path, **kw: SimpleNamespace(
                    st_dev=next(x.device for x in b.api_binds if x.target == path),
                    st_ino=next(x.inode for x in b.api_binds if x.target == path),
                    st_uid=0 if path == "/ear-c32/storage-sockets" else 10001,
                    st_gid=0 if path == "/ear-c32/storage-sockets" else 10001,
                    st_mode=next(x.mode for x in b.api_binds if x.target == path),
                ),
            }
        )
    )
    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "os", fake_os)
        patch.setitem(
            sys.modules,
            "sys",
            SimpleNamespace(
                argv=[
                    "probe",
                    m._CONFIG,
                    json.dumps([x.target for x in b.api_binds]),
                    str(started_ns),
                ]
            ),
        )
        patch.setitem(sys.modules, "pathlib", SimpleNamespace(Path=ProbePath))
        patch.setitem(sys.modules, "ear_api.models", SimpleNamespace(load_json_object=load_config))
        patch.setitem(
            sys.modules,
            "ear_api.multiuser",
            SimpleNamespace(
                MultiuserSettings=SimpleNamespace(model_validate=lambda _: settings),
            ),
        )
        patch.setitem(
            sys.modules, "ear_api.private_settings", SimpleNamespace(PrivateSettingsFile=store)
        )
        rejected = daemon_access or case in {
            "config-after-start",
            "config-stat-race",
            "foreignGroup",
            "primary-plus-foreignGroup",
            "hostGroup",
        }
        if rejected:
            with pytest.raises(AssertionError):
                exec(compile(m._API_PROBE, "<synthetic-api-probe>", "exec"), {})
        else:
            exec(compile(m._API_PROBE, "<synthetic-api-probe>", "exec"), {})
    captured = capsys.readouterr()
    assert captured.err == "" and SECRET not in captured.out
    if rejected:
        assert captured.out == ""
    else:
        info = json.loads(captured.out)
        assert info["static_accounts"] == (0 if fresh else 2)
        assert info["managed_accounts_only"] is fresh
        assert info["origins"] == [p.inventory.public_origin]
        assert info["config_sha256"] == b.api_config_sha256
        assert "accounts" not in info and "credentials" not in info
        assert len(accesses) == 3
        # Metadata must be derived from the very bytes whose hash is returned.
        assert len(loaded) == 1
        assert info["config_sha256"] == hashlib.sha256(loaded[0]).hexdigest()


def test_assemble_builds_actual_clients_backend_and_only_fixed_selectors(
    production, api, monkeypatch
):
    p = production
    mapped = m.assemble(p.inventory, p.path, p.binding)
    assert type(mapped) is m.MappedRuntime
    assert type(mapped.directory) is m.DrainingDirectoryClient
    assert isinstance(mapped.directory, ManagedDirectoryClient)
    assert type(mapped.layout) is m.DrainingLayoutClient
    assert isinstance(mapped.layout, MappedLayoutClient)
    assert type(mapped.backend) is OctopusMappedBackend
    assert mapped.backend.inventory is mapped.layout.inventory is p.inventory
    assert mapped.backend.layout is mapped.layout
    assert mapped.backend.attest is mapped.directory._check_target
    fixed = m.launch.build_argv(p.path, "layout", extra_argv=("verify", m._CONFIG))[:-2]
    assert mapped.directory._argv == m.launch.build_argv(p.path, "directory")
    assert mapped.layout.launcher == fixed and mapped.layout.api_config == Path(m._CONFIG)
    assert mapped.layout.check_view(p.inventory) is None
    assert mapped.backend.check_launches(p.inventory, mapped.directory, mapped.layout) is True
    assert mapped.directory._check_target() is None
    exchange = Mock(return_value={"status": "unclaimed"})
    monkeypatch.setattr(m, "_helper_exchange", exchange)
    assert mapped.layout.require_unclaimed("synthetic-lane") is None
    args, frame = exchange.call_args.args
    assert args == m.launch.build_argv(p.path, "service_verify")
    assert json.loads(frame) == {"version": 1, "op": "unclaimed", "subject": "synthetic-lane"}
    exchange.reset_mock()
    with pytest.raises(ValueError, match=ERROR):
        mapped.layout.is_unclaimed("../not-a-selector")
    exchange.assert_not_called()


def test_assembly_unknown_selector_never_dispatches(production, monkeypatch):
    denied = Mock(side_effect=AssertionError("unknown selector executed"))
    monkeypatch.setattr(m.launch, "subprocess", SimpleNamespace(Popen=denied))
    for operation, subject, extra in (
        ("shell", None, ()),
        ("recording", "unknown-lane", ()),
        ("layout", None, ("verify", "/other/config.json")),
    ):
        with pytest.raises(ValueError):
            m.launch.build_argv(production.path, operation, subject, extra_argv=extra)
    denied.assert_not_called()


def test_assemble_verifier_refuses_equal_inventory_clone_and_tampered_argv(production, api):
    p = production
    mapped = m.assemble(p.inventory, p.path, p.binding)
    verify = mapped.layout.view_is_verified
    args = (p.inventory, p.binding.resource_root, mapped.layout.launcher, Path(m._CONFIG))
    assert verify(*args) is True
    api.calls.clear()
    with pytest.raises(ValueError, match=ERROR):
        verify(p.inventory.model_copy(), *args[1:])
    mapped.directory._argv += ("--unreviewed",)
    with pytest.raises(ValueError, match=ERROR):
        verify(*args)
    assert not api.calls


def assert_flock(path, *, held):
    """An independent open must contend with the actual kernel lock, not a Mock."""
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        if held:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@pytest.fixture
def smoke(production, tmp_path, monkeypatch):
    p = production
    real_fstat = m.os.fstat

    def fstat(fd):
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == (p.binding.smoke_device, p.binding.smoke_inode):
            return host_owner(info)
        return info

    # Real open/stat/flock/close, with owner metadata only for the pinned fixture.
    monkeypatch.setattr(m.os, "fstat", fstat)
    monkeypatch.setattr(m, "_SMOKE", p.smoke_path)
    lock = m.SmokeLock(p.binding)
    slot_path = tmp_path / "slot"
    slot_path.mkdir(mode=0o700)
    slot = FairSlot(slot_path, ())
    slot.initialize()
    opened = []
    real_open = os.open

    def open_file(path, flags, *args, **kwargs):
        if path == p.smoke_path.name:
            opened.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(m.os, "open", open_file)
    yield SimpleNamespace(
        lock=lock, path=p.smoke_path, slot=slot, slot_path=slot_path, opened=opened
    )
    # Fixture cleanup is not runtime recovery. Never leave an FD open on failures.
    if lock.fd is not None:
        os.close(lock.fd)
        lock.fd = None


def test_smoke_real_nonblocking_contention_keeps_the_existing_inode(smoke):
    old = smoke.path.stat()
    legacy = os.open(smoke.path, os.O_RDWR)
    try:
        fcntl.flock(legacy, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert smoke.lock.acquire() is False
        assert smoke.lock.fd is None and smoke.lock.unknown is False
        assert smoke.path.stat() == old
    finally:
        os.close(legacy)
    assert smoke.lock.acquire() is True
    assert smoke.lock.fd is not None
    assert_flock(smoke.path, held=True)
    with pytest.raises(ValueError, match=ERROR):
        smoke.lock.acquire()
    smoke.lock.release()
    assert smoke.lock.fd is None and smoke.path.stat() == old
    assert_flock(smoke.path, held=False)
    required = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    assert len(smoke.opened) == 2 and all(flags & required == required for flags in smoke.opened)
    assert all(not flags & os.O_CREAT for flags in smoke.opened)


@pytest.mark.parametrize("case", ["uid", "gid", "mode", "hardlink", "symlink", "pin", "race"])
def test_smoke_refuses_rebinding_and_bad_metadata(smoke, monkeypatch, case):
    if case in {"uid", "gid"}:
        real_fstat = m.os.fstat
        monkeypatch.setattr(
            m.os, "fstat", lambda fd: host_owner(real_fstat(fd), **{f"st_{case}": 110000})
        )
    elif case == "mode":
        smoke.path.chmod(0o640)
    elif case == "hardlink":
        os.link(smoke.path, smoke.path.with_name("alias.lock"))
    elif case == "symlink":
        original = smoke.path.rename(smoke.path.with_name("original.lock"))
        smoke.path.symlink_to(original)
    elif case == "pin":
        smoke.lock.binding = smoke.lock.binding.model_copy(update={"smoke_inode": 1})
    else:
        real_stat = os.stat

        def raced(path, *args, **kwargs):
            value = real_stat(path, *args, **kwargs)
            return SimpleNamespace(st_dev=value.st_dev, st_ino=value.st_ino + 1)

        monkeypatch.setattr(m.os, "stat", raced)
    with pytest.raises((ValueError, OSError)):
        smoke.lock.acquire()
    assert smoke.lock.fd is None and not smoke.lock.unknown
    if case != "symlink":
        assert_flock(smoke.path, held=False)


def test_old_service_busy_means_no_super_dispatch_or_idle_probe(smoke, monkeypatch):
    dispatched = Mock(side_effect=AssertionError("busy legacy lock must veto dispatch"))
    monkeypatch.setattr(runtime.Runtime, "_mapped_recording", dispatched)
    host = m.OctopusRuntime(m.HostConfig(), smoke.slot_path, smoke=smoke.lock)
    probe = Mock(side_effect=AssertionError("idle check is not a lock"))
    eligible = Mock(side_effect=AssertionError("busy must not inspect eligibility"))
    view = Mock(side_effect=AssertionError("busy must not reach recording view"))
    work = {"lane": runtime.MappedWork((sys.executable,), probe, Mock())}
    fd = os.open(smoke.path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = host._mapped_recording({"lane"}, work, eligible, view, Event())
        assert result == recording_slot.Result("busy")
        assert smoke.slot.pending() is None
    finally:
        os.close(fd)
    for callback in (dispatched, probe, eligible, view):
        callback.assert_not_called()


@pytest.mark.parametrize("status", ["idle", "refused", "stopped"])
def test_wrapped_super_holds_flock_for_the_entire_call_and_releases_known(
    smoke, monkeypatch, status
):
    host = m.OctopusRuntime(m.HostConfig(), smoke.slot_path, smoke=smoke.lock)
    stages = []

    def checked_super(self, active, work, eligible, check_view, stop):
        assert self is host
        for stage in ("selection", "preflight", "grant-write", "grant-flush", "wait", "reply"):
            assert_flock(smoke.path, held=True)
            stages.append(stage)
        return recording_slot.Result(status, "lane")

    monkeypatch.setattr(runtime.Runtime, "_mapped_recording", checked_super)
    assert host._mapped_recording(set(), {}, Mock(), Mock(), Event()).status == status
    assert stages == ["selection", "preflight", "grant-write", "grant-flush", "wait", "reply"]
    assert smoke.lock.fd is None and not smoke.lock.unknown and smoke.slot.pending() is None
    assert_flock(smoke.path, held=False)


def hold_claim(slot_path):
    slot = FairSlot(
        slot_path, (Binding("lane", lambda: Snapshot(Readiness.READY), lambda _: None),)
    )
    with slot.acquire(freeze_on_unknown=True) as lease:
        assert lease is not None
        lease.hold()
    return slot.pending()


def test_exception_retains_smoke_until_explicit_external_recovery(smoke, monkeypatch):
    host = m.OctopusRuntime(m.HostConfig(), smoke.slot_path, smoke=smoke.lock)
    claim = hold_claim(smoke.slot_path)
    failed = Mock(side_effect=KeyboardInterrupt)
    monkeypatch.setattr(runtime.Runtime, "_mapped_recording", failed)
    with pytest.raises(KeyboardInterrupt):
        host._mapped_recording(set(), {}, Mock(), Mock(), Event())
    assert smoke.lock.unknown and smoke.slot.pending() == claim
    assert_flock(smoke.path, held=True)
    with pytest.raises(ValueError, match=ERROR):
        smoke.lock.release()
    with pytest.raises(SlotStateError):
        smoke.slot.resolve("0" * 32)
    assert_flock(smoke.path, held=True)
    stop = Event()
    stop.set()
    assert host._mapped_recording(set(), {}, Mock(), Mock(), stop).status == "slot_held"
    assert len(smoke.opened) == 1 and failed.call_count == 1
    smoke.slot.resolve(claim.token)
    assert host._mapped_recording(set(), {}, Mock(), Mock(), stop).status == "stopped"
    assert smoke.lock.fd is None and not smoke.lock.unknown
    assert_flock(smoke.path, held=False)


def protocol_argv(tmp_path, smoke_path, outcome):
    """Two real private pipes: host continue, then stock _worker grant/flush.

    A synthetic native peer checks an empty spool and kernel contention. No
    native recognizer, Storage publisher, model, daemon or socket is contacted.
    """
    marks = tmp_path / "protocol-stages.txt"
    spool = tmp_path / "empty-spool"
    spool.mkdir(mode=0o700)
    prelude = f"""
import fcntl, json, os, pathlib, sys
lock = pathlib.Path({str(smoke_path)!r})
marks = pathlib.Path({str(marks)!r})
def held(stage):
    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError('smoke not held at ' + stage)
    finally:
        os.close(fd)
    with marks.open('a') as stream:
        stream.write(stage + '\\n')
"""
    native = tmp_path / "synthetic-native.py"
    native.write_text(
        prelude
        + f"""
assert sys.argv[1:] == ['--scheduled-once']
assert json.loads(sys.stdin.buffer.readline()) == {{'synthetic': True}}
assert not list(pathlib.Path({str(spool)!r}).iterdir())
held('native-preflight')
print('{{"status":"awaiting_admission"}}', flush=True)
assert sys.stdin.buffer.readline() == b'grant\\n'
held('native-admitted')
held('native-before-reply')
status = {"commit_unknown" if outcome == "commit_unknown" else "idle"!r}
print(json.dumps(dict(module='adapter', event_id=None, root_feedback_id='system',
                      depth=0, status=status)), flush=True)
raise SystemExit(1 if status == 'commit_unknown' else 0)
"""
    )
    outer = tmp_path / "synthetic-mapped-gate.py"
    outer.write_text(
        prelude
        + f"""
from contextlib import contextmanager
from types import SimpleNamespace
sys.path.insert(0, {str(HERE)!r})
import recording_slot
held('at-gate')
print('{{"status":"at_gate"}}', flush=True)
permission = sys.stdin.buffer.read()
assert permission == b'continue\\n'
real_popen = recording_slot.subprocess.Popen
class Pipe:
    def __init__(self, inner):
        self.inner = inner
        self.granted = False
    def write(self, frame):
        if frame == b'grant\\n':
            self.granted = True
            held('grant-write')
        return self.inner.write(frame)
    def flush(self):
        if self.granted:
            held('grant-flush')
        return self.inner.flush()
    def close(self):
        return self.inner.close()
def popen(*args, **kwargs):
    child = real_popen(*args, **kwargs)
    class Observed:
        def __enter__(self):
            running = child.__enter__()
            return SimpleNamespace(stdin=Pipe(running.stdin),
                                   stdout=running.stdout, wait=running.wait)
        def __exit__(self, *exc):
            return child.__exit__(*exc)
    return Observed()
recording_slot.subprocess = SimpleNamespace(Popen=popen, PIPE=-1, DEVNULL=-3)
@contextmanager
def grant():
    held('grant-enter')
    yield True
    held('grant-exit')
status = recording_slot._worker({str(native)!r}, b'{{"synthetic":true}}\\n', grant)
held('mapped-after-call')
if {outcome!r} == 'lost':
    assert status == 'idle'
    raise SystemExit(1)
print(json.dumps({{'status':status}}, separators=(',', ':')), flush=True)
raise SystemExit(1 if status == 'commit_unknown' else 0)
"""
    )
    return (sys.executable, "-I", "-B", str(outer)), marks


@pytest.mark.parametrize("outcome", ["idle", "lost", "commit_unknown"])
def test_full_runtime_real_recording_protocol_and_durable_dual_lock(
    wiring,
    smoke,
    tmp_path,
    monkeypatch,
    capfd,
    outcome,
):
    cfg, mapped, slot_path, events = wiring
    argv, marks = protocol_argv(tmp_path, smoke.path, outcome)
    slot = FairSlot(slot_path, ())
    probes = []
    calls = []
    actual_call = runtime.mapped_recording.call_lane

    def probe():
        assert_flock(smoke.path, held=True)
        probes.append("gate" if marks.exists() else "selection")
        # The durable lease's own kernel lock also spans selection and permission.
        with pytest.raises(SlotBusy):
            slot.pending()
        return Readiness.READY

    def call(launcher, *, permit):
        assert tuple(launcher) == argv
        assert_flock(smoke.path, held=True)
        try:
            return actual_call(launcher, permit=permit)
        finally:
            assert_flock(smoke.path, held=True)
            calls.append("complete")

    monkeypatch.setattr(runtime.mapped_recording, "call_lane", call)
    extraction = Mock(return_value=False)

    def ready(lane, check):
        assert lane.plan.subject == C
        check()
        return runtime.MappedWork(argv, probe, extraction)

    mapped.backend.verify_ready.side_effect = ready
    reports = []
    host = m.OctopusRuntime(cfg, slot_path, mapped=mapped, smoke=smoke.lock)
    result = host.run(serve=False, stop=Event(), report=reports.append)
    assert (
        result.recording
        == {"idle": "idle", "lost": "unknown", "commit_unknown": "commit_unknown"}[outcome]
    )
    assert result.recording_lane == C and result.provisioning == {C: "ready"}
    assert result.prerequisites == {C: "verified"}
    assert reports == [result] and calls == ["complete"]
    assert "selection" in probes and "gate" in probes
    stages = marks.read_text().splitlines()
    assert set(stages) == {
        "at-gate",
        "native-preflight",
        "grant-enter",
        "grant-write",
        "grant-flush",
        "grant-exit",
        "native-admitted",
        "native-before-reply",
        "mapped-after-call",
    }
    assert all(stages.count(stage) == 1 for stage in stages)
    claim = slot.pending()
    if outcome == "idle":
        assert claim is None and smoke.lock.fd is None and not smoke.lock.unknown
        assert_flock(smoke.path, held=False)
    else:
        assert claim is not None and claim.lane == C and len(claim.token) == 32
        assert smoke.lock.unknown and smoke.lock.fd is not None
        assert_flock(smoke.path, held=True)
        state_before = (slot_path / "slot.json").read_bytes()
        fd = smoke.lock.fd
        for _ in range(2):
            repeated = host.run(serve=False, stop=Event(), report=reports.append)
            assert repeated.recording == "slot_held" and repeated.recording_lane == C
            assert smoke.lock.fd == fd and slot.pending() == claim
            assert (slot_path / "slot.json").read_bytes() == state_before
        assert len(smoke.opened) == 1 and calls == ["complete"]
        with pytest.raises(ValueError, match=ERROR):
            smoke.lock.release()
        with pytest.raises(SlotStateError):
            slot.resolve("0" * 32)
        assert slot.pending() == claim
        slot.resolve(claim.token)  # Explicit synthetic operator proof, not runtime cleanup.
        stop = Event()
        stop.set()
        assert host._mapped_recording(set(), {}, Mock(), Mock(), stop).status == "stopped"
        assert len(smoke.opened) == 1 and smoke.lock.fd is None and not smoke.lock.unknown
        assert_flock(smoke.path, held=False)
        assert claim.token not in json.dumps([asdict(report) for report in reports])
    assert events.count("prepare") == events.count("publish") == events.count("services") == 1
    assert capfd.readouterr() == ("", "")


def test_park_only_observes_operator_resolution_without_auto_clear(smoke, monkeypatch):
    claim = hold_claim(smoke.slot_path)
    assert smoke.lock.acquire()
    smoke.lock.unknown = True
    observed = []
    handlers = {sig: object() for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    previous = dict(handlers)
    transitions = []

    def install(sig, handler):
        transitions.append(sig)
        old, handlers[sig] = handlers[sig], handler
        return old

    def wait(delay):
        assert delay == 1 and smoke.lock.unknown
        assert_flock(smoke.path, held=True)
        assert smoke.slot.pending() == claim
        observed.append("pending")
        for handler in handlers.values():
            handler(0, None)  # TERM/INT/HUP don't release or resolve.
        assert smoke.slot.pending() == claim
        if len(observed) == 2:
            smoke.slot.resolve(claim.token)
        assert len(observed) <= 2

    no_resolve = Mock(side_effect=AssertionError("park attempted automatic resolution"))
    real_resolve = FairSlot.resolve
    # The test's operator uses the captured implementation, never park's API.
    monkeypatch.setattr(smoke.slot, "resolve", lambda token: real_resolve(smoke.slot, token))
    monkeypatch.setattr(FairSlot, "resolve", no_resolve)
    monkeypatch.setattr(m, "signal", SimpleNamespace(**(vars(signal) | {"signal": install})))
    monkeypatch.setattr(m, "time", SimpleNamespace(sleep=wait))
    smoke.lock.park(smoke.slot_path)
    no_resolve.assert_not_called()
    assert observed == ["pending", "pending"] and smoke.slot.pending() is None
    assert handlers == previous and len(transitions) == 6
    assert smoke.lock.fd is None and not smoke.lock.unknown
    assert_flock(smoke.path, held=False)


def test_park_does_not_release_when_slot_readback_fails(smoke, monkeypatch):
    claim = hold_claim(smoke.slot_path)
    assert smoke.lock.acquire()
    smoke.lock.unknown = True
    state = smoke.slot_path / "slot.json"
    original = state.read_bytes()
    state.write_text("invalid synthetic slot state")

    class EndObservation(Exception):
        pass

    def wait(delay):
        assert_flock(smoke.path, held=True)
        assert smoke.lock.unknown
        raise EndObservation

    monkeypatch.setattr(m, "time", SimpleNamespace(sleep=wait))
    with pytest.raises(EndObservation):
        smoke.lock.park(smoke.slot_path)
    assert smoke.lock.unknown and smoke.lock.fd is not None
    assert_flock(smoke.path, held=True)
    assert state.read_text() == "invalid synthetic slot state"
    state.write_bytes(original)
    assert smoke.slot.pending() == claim


def test_declared_host_control_mount_is_rejected_before_docker(production):
    p = production
    host = p.inventory.managed_runtime_resources_directory.parent
    i = host.stat()
    bind = m.ApiBind(
        source=host,
        target="/ear-c32/host-control",
        device=i.st_dev,
        inode=i.st_ino,
        uid=1000,
        gid=1000,
        mode=i.st_mode,
        read_only=True,
    )
    binding = m.BindingConfig.model_validate(
        p.binding.model_dump()
        | {
            "api_binds": (*p.binding.api_binds, bind),
        }
    )
    with pytest.raises(ValueError, match=ERROR):
        m.ApiView(p.inventory, binding, p.path)


def test_main_fail_closed_reports_no_secret_or_diagnostics(tmp_path, monkeypatch, capfd):
    monkeypatch.setattr(m.launch, "_protected_bytes", Mock(side_effect=OSError(SECRET)))
    mask = Mock()
    monkeypatch.setattr(m.os, "umask", mask)
    assert (
        m.main(
            [
                "--config",
                str(tmp_path / "config.json"),
                "--assembly",
                str(tmp_path / "assembly.json"),
                "--binding",
                str(tmp_path / "binding.json"),
                "--slot-directory",
                str(tmp_path / "slot"),
                "--mapped",
                "--once",
            ]
        )
        == 1
    )
    mask.assert_called_once_with(0o077)
    captured = capfd.readouterr()
    assert captured.err == "" and SECRET not in captured.out
    assert json.loads(captured.out) == asdict(m.Report("unavailable"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "subjects",
    [
        None,
        [],
        ["static-alpha"],
        ["static-alpha"] * 2,
        ["static-alpha", "../wrong"],
        ["static-alpha", True],
    ],
)
def test_static_subject_metadata_is_required_and_closed(api, subjects):
    api.info["static_subjects"] = subjects
    with pytest.raises(ValueError, match=ERROR):
        api.view()


def existing_selectors(p):
    """Synthetic release metadata only; no actual namespace or deployment."""
    by_target = {b.target: b for b in p.binding.api_binds}
    manifest = p.path.parent / "existing-config"
    manifest.mkdir(mode=0o700)
    info = manifest.stat()
    extra_bind = m.launch.DirectoryBind(
        str(manifest),
        "/ear-c32/existing",
        m.launch.InodePin(info.st_dev, info.st_ino, 110000, 110000, info.st_mode),
        True,
    )
    common = (
        *(
            by_target[t].directory_bind(read_only=True)
            for t in (
                "/ear-c32/directory",
                "/ear-c32/policy",
                "/ear-c32/api-config",
            )
        ),
        extra_bind,
    )
    selectors = [
        (None, "catalog"),
        *(
            (account["subject"], action)
            for account in p.static
            for action in ("verify", "recording", "extraction")
        ),
    ]
    return tuple(
        m.launch.LaunchSpec(
            "service_verify",
            subject,
            ("existing", action),
            m.existing_runtime._ENTRYPOINT,
            m.existing_runtime.arguments(action, subject),
            common,
        )
        for subject, action in selectors
    )


def test_assemble_installs_concrete_existing_resolver(production, api):
    p = production
    extra = existing_selectors(p)
    p.path.write_text(
        json.dumps(asdict(replace(p.assembly, launches=(*p.assembly.launches, *extra))))
    )
    mapped = m.assemble(p.inventory, p.path, p.binding)
    assert mapped.existing is not None
    assert type(mapped.existing.accounts) is m.existing_runtime.RemoteAccounts
    assert mapped.existing.verify_ready.__self__ is mapped.existing.accounts
    mapped.check_launches(p.inventory)
    assert mapped.reserved_subjects() == frozenset(a["subject"] for a in p.static)
    assert mapped.existing.accounts.subjects == mapped.reserved_subjects()
    for action in ("verify", "recording", "extraction"):
        assert mapped.existing.accounts.argv(action, "static-alpha") == m.launch.build_argv(
            p.path,
            "service_verify",
            "static-alpha",
            ("existing", action),
        )


@pytest.mark.parametrize(
    "fault", ["missing", "writable", "entrypoint", "arguments", "subjects", "policy-source"]
)
def test_existing_assembly_is_exact_read_only_and_api_bound(production, api, fault):
    p = production
    extra = list(existing_selectors(p))
    if fault == "missing":
        extra.pop()
    elif fault == "subjects":
        extra = [
            replace(
                s,
                subject="different-static",
                arguments=m.existing_runtime.arguments(s.extra_argv[-1], "different-static"),
            )
            if s.subject == "static-alpha"
            else s
            for s in extra
        ]
    elif fault in {"writable", "policy-source"}:
        common = list(extra[0].binds)
        common[1] = replace(
            common[1],
            **(
                {"read_only": False}
                if fault == "writable"
                else {"source": str(p.path.parent / "copied-policy")}
            ),
        )
        extra = [replace(s, binds=tuple(common)) for s in extra]
    elif fault == "entrypoint":
        extra[1] = replace(extra[1], entrypoint="/opt/ear-c32/unreviewed.py")
    else:
        extra[1] = replace(extra[1], arguments=("--unsafe",))
    p.path.write_text(
        json.dumps(asdict(replace(p.assembly, launches=(*p.assembly.launches, *extra))))
    )
    with pytest.raises(ValueError):
        mapped = m.assemble(p.inventory, p.path, p.binding)
        mapped.check_launches(p.inventory)


@pytest.mark.parametrize("role", ["recording", "extraction"])
def test_registered_retained_probe_api_preserves_existing_selectors(production, api, role):
    p = production
    extra = existing_selectors(p)
    retained = m.launch.retained_probe_spec(
        "static-alpha",
        role,
        pins={b.target: b.pin for b in role_binds(role)},
        authority=extra[0].binds,
    )
    p.path.write_text(
        json.dumps(asdict(replace(p.assembly, launches=(*p.assembly.launches, *extra, retained))))
    )
    view = m.ApiView(p.inventory, p.binding, p.path)
    command = view.retained_probe_argv("static-alpha", role)
    assert command == m.launch.build_argv(p.path, "retained_probe", "static-alpha", (role,))
    assert m.launch.load_assembly(p.path).launches[6:13] == extra
    for subject, requested in (
        ("static-beta", role),
        ("fresh-user", role),
        ("static-alpha", "shell"),
    ):
        with pytest.raises(ValueError):
            view.retained_probe_argv(subject, requested)


@pytest.mark.parametrize(
    "fault", ["no-existing", "wrong-subject", "authority-copy", "duplicate-role"]
)
def test_retained_probe_must_belong_to_existing_live_api_catalog(production, api, fault):
    p = production
    extra = existing_selectors(p)
    common = extra[0].binds
    if fault == "authority-copy":
        common = (replace(common[0], source=str(p.path.parent / "copied-authority")), *common[1:])
    retained = m.launch.retained_probe_spec(
        "other" if fault == "wrong-subject" else "static-alpha",
        "recording",
        pins={b.target: b.pin for b in role_binds()},
        authority=common,
    )
    launches = (*p.assembly.launches, *(() if fault == "no-existing" else extra), retained)
    with pytest.raises(ValueError):
        if fault == "duplicate-role":
            launches = (*launches, replace(retained, subject="static-beta"))
        p.path.write_text(json.dumps(asdict(replace(p.assembly, launches=launches))))
        m.ApiView(p.inventory, p.binding, p.path)


@pytest.fixture
def fresh(production, api, monkeypatch):
    p = production
    api.network_calls = []

    def controller(args, **kwargs):
        assert args[:3] == ["/usr/bin/sudo", "-n", clean_network_guard.FRESH_CONTROL]
        assert args[3] in {"set-local", "gate"} and args[-1] == "-"
        api.network_calls.append(args[3])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(clean_network_guard.subprocess, "run", controller)
    p.binding = p.fresh_binding
    api.info.update(static_accounts=0, static_subjects=[], managed_accounts_only=True)
    api.view = m.ApiView(p.inventory, p.binding, p.path)
    return p, api


def test_explicit_fresh_attests_zero_static_and_builds_without_existing(fresh):
    p, api = fresh
    api.view()
    assert api.view.static_subjects == api.view.existing_subjects == frozenset()
    mapped = m.assemble(p.inventory, p.path, p.binding)
    mapped.check_launches(p.inventory)
    assert mapped.existing is None and mapped.reserved_subjects() == frozenset()
    assert api.network_calls and set(api.network_calls) == {"set-local", "gate"}
    assert mapped.backend.fresh_network is True
    assert mapped.backend._broker_target() is mapped.backend.attest.docker_target()
    assert mapped.backend._broker_target().client == Path(p.binding.fresh_docker.client)
    assert all(
        call.kwargs == {"fresh": p.binding.fresh_docker.model_dump(mode="json")}
        for call in api.broker.call_args_list
    )
    assert len(p.assembly.launches) == 6
    api.info["static_accounts"] = 2
    api.info["static_subjects"] = ["static-alpha", "static-beta"]
    with pytest.raises(ValueError):
        mapped.check_launches(p.inventory)


@pytest.mark.parametrize(
    "change",
    [
        {"static_accounts": 1},
        {"static_accounts": 2},
        {"static_accounts": False},
        {"static_subjects": ["unexpected"]},
        {"static_subjects": None},
        {"managed_accounts_only": False},
        {"managed_accounts_only": 1},
        {"origins": []},
        {"origins": ["http://127.0.0.1:18286"]},
        {"mode": "preview"},
        {"directory": "None"},
        {"registry": "None"},
        {"resources": "None"},
        {"policy": "None"},
        {"storage_socket": "None"},
    ],
)
def test_fresh_does_not_accept_static_or_unbound_server_metadata(fresh, change):
    _, api = fresh
    api.info.update(change)
    with pytest.raises(ValueError, match=ERROR):
        api.view()


def test_default_existing_rejects_zero_static_opt_in(api):
    api.info.update(static_accounts=0, static_subjects=[], managed_accounts_only=True)
    with pytest.raises(ValueError, match=ERROR):
        api.view()


def test_fresh_warm_probe_exec_uses_same_bound_target(fresh):
    p, api = fresh
    warm = Mock()
    warm.query.return_value = [api.info, None]
    api.view.warm = warm
    api.view()
    args = warm.query.call_args.args[1]
    pin = p.binding.fresh_docker
    assert args[:6] == (
        pin.client,
        "--config",
        "/proc/self/fd",
        "--host",
        "unix://" + pin.socket,
        "exec",
    )
    assert api.view.docker_target().socket == Path(pin.socket)


def test_fresh_refuses_existing_selectors(production):
    p = production
    extra = existing_selectors(p)
    p.path.write_text(
        json.dumps(asdict(replace(p.assembly, launches=(*p.assembly.launches, *extra))))
    )
    binding = p.fresh_binding
    with pytest.raises(ValueError, match=ERROR):
        m.ApiView(p.inventory, binding, p.path)


@pytest.mark.parametrize("reply", [{"status": "unknown"}, {"status": "claimed"}, {}])
def test_fresh_still_requires_unclaimed_resource_proof(fresh, monkeypatch, reply):
    p, api = fresh
    mapped = m.assemble(p.inventory, p.path, p.binding)
    exchange = Mock(return_value=reply)
    monkeypatch.setattr(m, "_helper_exchange", exchange)
    with pytest.raises(runtime.UnknownOutcome, match="not proven absent"):
        mapped.layout.require_unclaimed("new-user")
    exchange.assert_called_once()
    assert api.calls  # Never bypass the live API proof to check resources.


@pytest.mark.parametrize("mode", ["fresh", "existing"])
def test_cli_installation_mode_must_match_binding(production, monkeypatch, capfd, mode):
    p = production
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.launch, "_protected_bytes", lambda _: b"{}")
    config = m.HostConfig(enabled=True, inventory=p.inventory)
    binding = p.binding if mode == "fresh" else p.fresh_binding
    monkeypatch.setattr(
        m,
        "read_document",
        lambda path: config.model_dump() if path.name == "host.json" else binding.model_dump(),
    )
    assemble = Mock(side_effect=AssertionError("mismatched mode assembled"))
    monkeypatch.setattr(m, "assemble", assemble)
    assert (
        m.main(
            [
                "--config",
                str(p.path.parent / "host.json"),
                "--assembly",
                str(p.path),
                "--binding",
                str(p.path.parent / "binding.json"),
                "--slot-directory",
                str(p.path.parent / "slot"),
                "--mapped",
                "--once",
                "--installation-mode",
                mode,
            ]
        )
        == 1
    )
    assemble.assert_not_called()
    assert json.loads(capfd.readouterr().out)["status"] == "unavailable"


@pytest.mark.parametrize("mode", ["existing", "fresh"])
def test_cli_explicit_mode_reaches_assembly_without_live_operations(
    production, monkeypatch, capfd, mode
):
    p = production
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.launch, "_protected_bytes", lambda _: b"{}")
    config = m.HostConfig(enabled=True, inventory=p.inventory)
    binding = p.fresh_binding if mode == "fresh" else p.binding
    monkeypatch.setattr(
        m,
        "read_document",
        lambda path: config.model_dump() if path.name == "host.json" else binding.model_dump(),
    )
    assembled = object()
    assemble = Mock(return_value=assembled)
    run = Mock(return_value=m.Report("done"))
    host = Mock(return_value=SimpleNamespace(run=run))
    monkeypatch.setattr(m, "assemble", assemble)
    monkeypatch.setattr(m, "OctopusRuntime", host)
    assert (
        m.main(
            [
                "--config",
                str(p.path.parent / "host.json"),
                "--assembly",
                str(p.path),
                "--binding",
                str(p.path.parent / "binding.json"),
                "--slot-directory",
                str(p.path.parent / "slot"),
                "--mapped",
                "--once",
                "--installation-mode",
                mode,
                *(["--provision-only"] if mode == "fresh" else []),
            ]
        )
        == 0
    )
    assert assemble.call_args.args[2].installation_mode == mode
    assert host.call_args.kwargs["mapped"] is assembled
    assert run.call_args.kwargs["serve"] is False
    assert capfd.readouterr() == ("", "")


@pytest.mark.parametrize(
    "action",
    [
        ["--once"],
        ["--serve"],
        ["--provision-only", "--serve"],
        ["--once", "--provision-only", "--warm-helper-limit", "1"],
        ["--once", "--provision-only", "--account-purge"],
    ],
)
def test_generation_rejects_scheduler_cli_before_assembly(production, monkeypatch, capfd, action):
    p = production
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.launch, "_protected_bytes", lambda _: b"{}")
    config = m.HostConfig(enabled=True, inventory=p.inventory)
    monkeypatch.setattr(
        m,
        "read_document",
        lambda path: (
            config.model_dump() if path.name == "inventory.json" else p.fresh_binding.model_dump()
        ),
    )
    assemble = Mock(side_effect=AssertionError("ungranted assembly"))
    monkeypatch.setattr(m, "assemble", assemble)
    assert (
        m.main(
            [
                "--installation-mode",
                "fresh",
                "--mapped",
                "--config",
                "/host/inventory.json",
                "--assembly",
                "/host/assembly.json",
                "--binding",
                "/host/binding.json",
                "--slot-directory",
                "/host/slot",
                *action,
            ]
        )
        == 1
    )
    assert not assemble.called and json.loads(capfd.readouterr().out)["status"] == "unavailable"


@pytest.mark.parametrize(
    "wrong_arg", [None, "--slot-directory", "--assembly", "--binding", "--config"]
)
def test_v1_fresh_serve_only_at_exact_legacy_site(production, monkeypatch, capfd, wrong_arg):
    p = production
    root = p.path.parent
    monkeypatch.setattr(m, "_LEGACY_CLEAN", root)
    binding = m.BindingConfig.model_validate(
        p.binding.model_dump() | {"installation_mode": "fresh"}
    )
    m.ApiView(p.inventory, binding, p.path)  # also checks inventory paths and mounts
    with pytest.raises(ValueError):
        m.ApiView(
            p.inventory.model_copy(
                update={"managed_runtime_resources_directory": root / "other/lanes"}
            ),
            binding,
            p.path,
        )
    config = m.HostConfig(enabled=True, inventory=p.inventory)
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.launch, "_protected_bytes", lambda _: b"{}")
    monkeypatch.setattr(
        m,
        "read_document",
        lambda path: config.model_dump() if path.name == "inventory.json" else binding.model_dump(),
    )
    assembled, run = Mock(), Mock(return_value=m.Report("done"))
    monkeypatch.setattr(m, "assemble", assembled)
    monkeypatch.setattr(m, "OctopusRuntime", Mock(return_value=SimpleNamespace(run=run)))
    opts = ["--installation-mode", "fresh", "--mapped", "--serve"]
    for flag, name in [
        ("--config", "inventory.json"),
        ("--binding", "binding.json"),
        ("--assembly", "assembly.json"),
        ("--slot-directory", "slot"),
    ]:
        opts += [flag, str(root / ("unrecognized" if flag == wrong_arg else "host") / name)]
    assert m.main(opts) == (0 if wrong_arg is None else 1)
    assert assembled.called == run.called == (wrong_arg is None)
    if wrong_arg is None:
        assert run.call_args.kwargs["serve"] is True
    else:
        assert json.loads(capfd.readouterr().out)["status"] == "unavailable"


def test_fresh_refuses_retained_selectors(production):
    p = production
    authority = tuple(
        b for b in existing_selectors(p)[0].binds if isinstance(b, m.launch.DirectoryBind)
    )
    retained = m.launch.retained_probe_spec(
        "static-alpha",
        "recording",
        pins={b.target: b.pin for b in role_binds()},
        authority=authority,
    )
    p.path.write_text(
        json.dumps(asdict(replace(p.assembly, launches=(*p.assembly.launches, retained))))
    )
    binding = p.fresh_binding
    with pytest.raises(ValueError):
        m.ApiView(p.inventory, binding, p.path)


@pytest.mark.parametrize(
    "provisioning, expected",
    [({C: "ready"}, "done"), ({C: "unknown"}, "degraded"), ({C: "retry"}, "degraded")],
)
def test_provision_only_holds_fresh_lock_never_selects_work_or_touches_gpu(
    wiring, production, monkeypatch, provisioning, expected
):
    cfg, mapped, slot_path, _events = wiring
    lock = m.SmokeLock(production.fresh_binding)
    host = m.OctopusRuntime(cfg, slot_path, mapped=mapped, smoke=lock, provision_only=True)

    def under_lock(*args, **kwargs):
        assert_flock(production.fresh_binding.smoke_path, held=True)
        dispatcher = m.OctopusRuntime(
            cfg, slot_path, mapped=mapped, smoke=m.SmokeLock(production.fresh_binding)
        )
        with pytest.raises(ValueError, match=ERROR):
            dispatcher._mapped_recording(set(), {}, forbidden, forbidden, Event())
        assert m.SmokeLock(production.fresh_binding).acquire() is False
        return provisioning, provisioning

    reconcile = Mock(side_effect=under_lock)
    monkeypatch.setattr(host, "_reconcile", reconcile)
    forbidden = Mock(side_effect=AssertionError("work admission forbidden"))
    monkeypatch.setattr(host, "_mapped_recording", forbidden)
    monkeypatch.setattr(host, "_dispatch", forbidden)
    mapped.backend.verify_ready.side_effect = forbidden
    reports = []
    result = host.run(serve=False, stop=Event(), report=reports.append)
    assert result.status == expected and result.provisioning == provisioning
    assert result.prerequisites == {} and result.extraction == {}
    assert reconcile.call_count == 1 and not forbidden.called
    assert lock.fd is None and not lock.unknown
    assert_flock(production.fresh_binding.smoke_path, held=False)
    assert FairSlot(slot_path, ()).pending() is None


@pytest.mark.parametrize("publish", [False, True])
def test_account_only_readiness_is_publication_readback_not_service_preparation(
    env, wiring, production, monkeypatch, publish
):
    # Real mapped layout/account directory handlers; service verification is the
    # wiring fixture's synthetic backend, not a live PostgreSQL/Gateway proof.
    cfg, mapped, slot_path, events = wiring
    host = m.OctopusRuntime(
        cfg,
        slot_path,
        mapped=mapped,
        smoke=m.SmokeLock(production.fresh_binding),
        provision_only=True,
    )
    denied = Mock(side_effect=AssertionError("work admission forbidden"))
    monkeypatch.setattr(host, "_mapped_recording", denied)
    mapped.backend.verify_ready.side_effect = denied
    if not publish:
        # An apparent successful publish with no real CAS must NOT mark ready.
        monkeypatch.setattr(type(mapped.layout), "publish", lambda *args: events.append("no-cas"))
    report = host.run(serve=False, stop=Event(), report=lambda _: None)
    assert "prepare" in events and "services" in events
    assert env.directory.runtime_status(C) == ("active", "ready" if publish else "pending")
    assert report.provisioning[C] == ("ready" if publish else "unknown")
    assert report.recording is None and not report.extraction and not denied.called
    assert ("publish" in events) == publish


@pytest.mark.parametrize("case", ["held", "durable-unknown", "missing", "changed"])
def test_fresh_maintenance_refuses_before_provision(wiring, production, case):
    cfg, mapped, slot_path, events = wiring
    binding = production.fresh_binding
    dispatch = m.SmokeLock(binding)
    host = m.OctopusRuntime(
        cfg, slot_path, mapped=mapped, smoke=m.SmokeLock(binding), provision_only=True
    )
    if case == "held":
        assert dispatch.acquire()
        try:
            assert (
                host.run(serve=False, stop=Event(), report=lambda _: None).status
                == "offline_lock_busy"
            )
            assert_flock(binding.smoke_path, held=True)
        finally:
            dispatch.release()
    else:
        if case == "durable-unknown":
            claim = hold_claim(slot_path)
        elif case == "missing":
            binding.smoke_path.unlink()
        else:
            binding.smoke_path.write_bytes(b"0" * 64)
        with pytest.raises((ValueError, OSError)):
            host.run(serve=False, stop=Event(), report=lambda _: None)
        if case == "durable-unknown":
            assert FairSlot(slot_path, ()).pending() == claim
        if case == "missing":
            assert not binding.smoke_path.exists()
    assert not (slot_path.parent / runtime._BINDING).exists() and not events
    assert host.smoke.fd is None


def test_fresh_and_retained_do_not_substitute_each_others_lock(production, monkeypatch):
    p = production
    monkeypatch.setattr(m, "_SMOKE", p.smoke_path)
    lock = m.SmokeLock(p.fresh_binding)
    assert lock.acquire()
    try:
        assert_flock(p.fresh_binding.smoke_path, held=True)
        assert_flock(p.smoke_path, held=False)
    finally:
        lock.release()
    for wrong in (
        {**p.binding.model_dump(), "installation_mode": "fresh"},
        {**p.fresh_binding.model_dump(), "installation_mode": "existing"},
        {**p.fresh_binding.model_dump(), "smoke_path": str(p.smoke_path)},
        {**p.fresh_binding.model_dump(), "smoke_path": str(p.fresh_binding.smoke_path) + "/./"},
    ):
        with pytest.raises(ValidationError):
            m.BindingConfig.model_validate(wrong)
    other = p.fresh_binding.model_copy(update={"smoke_path": Path("/other/offline-execution/lock")})
    with pytest.raises(ValueError, match=ERROR):
        m.ApiView(p.inventory, other, p.path)


@pytest.mark.parametrize(
    "network, ports", [("host", {}), ("bridge", {}), ("none", {"80/tcp": [{}]})]
)
def test_fresh_admission_not_just_preflight_requires_private_api(fresh, network, ports):
    _, api = fresh
    api.inspect.update(network=network, ports=ports)
    with pytest.raises(ValueError, match=ERROR):
        api.view()
    assert not any(call[0] == "exec" for call in api.calls)


@pytest.mark.parametrize(
    "network, ports, accepted",
    [
        ("none", {}, True),
        ("host", {}, False),
        ("bridge", {}, False),
        ("none", {"80/tcp": [{}]}, False),
    ],
)
def test_no_network_api_preflight_never_admits_helpers(production, api, network, ports, accepted):
    p = production
    held = replace(p.assembly, trusted_network_no_docker=False)
    p.path.write_text(json.dumps(asdict(held)))
    api.view = m.ApiView(p.inventory, p.binding, p.path)
    api.inspect.update(network=network, ports=ports)
    if accepted:
        assert api.view.preflight_no_network() is None
    else:
        with pytest.raises(ValueError, match=ERROR):
            api.view.preflight_no_network()
    api.calls.clear()
    with pytest.raises(ValueError, match=ERROR):
        api.view()
    assert api.calls == []


@pytest.mark.parametrize("wrong", ["v1", "untagged", "no-origin", "bad-origin", "unknown-profile"])
def test_purge_profile_requires_independent_v2_binding_and_genesis(production, wrong):
    fields = production.fresh_binding.model_dump() | {
        "lifecycle_profile": "account-purge-v1",
        "device_never_generation": "4" * 64,
    }
    assert m.BindingConfig.model_validate(fields).device_never_generation == "4" * 64
    if wrong == "v1":
        fields = production.binding.model_dump() | {
            k: fields[k] for k in ("lifecycle_profile", "device_never_generation")
        }
    elif wrong == "untagged":
        fields.pop("lifecycle_profile")
    elif wrong == "no-origin":
        fields.pop("device_never_generation")
    elif wrong == "bad-origin":
        fields["device_never_generation"] = "unknown"
    else:
        fields["lifecycle_profile"] = "anything-goes"
    with pytest.raises(ValidationError):
        m.BindingConfig.model_validate(fields)


@pytest.mark.parametrize("status", ["idle", "completed", "failed"])
def test_new_v2_purge_holds_all_locks_and_never_reconciles(production, wiring, monkeypatch, status):
    monkeypatch.syspath_prepend(str(HERE))
    import mapped_cleanup_services as drains
    import v2_purge_scope

    cfg, mapped, slot_path, _ = wiring
    mapped.backend.purge_only = True
    b = m.BindingConfig.model_validate(
        production.fresh_binding.model_dump()
        | {"lifecycle_profile": "account-purge-v1", "device_never_generation": "0" * 64}
    )
    lock = m.SmokeLock(b)
    host = m.OctopusRuntime(
        cfg, slot_path, mapped=mapped, smoke=lock, provision_only=True, account_purge=True
    )
    monkeypatch.setattr(drains, "_dispatch_quiet", lambda *_: None)  # No systemd fixture here.
    genesis = Mock()
    monkeypatch.setattr(v2_purge_scope, "verify_genesis", genesis)
    observed = []

    def purge(_, __, ___, ____, *, services, held):
        held()
        assert_flock(slot_path.parent / runtime._LOCK, held=True)
        assert_flock(slot_path / "slot.lock", held=True)
        assert_flock(b.smoke_path, held=True)
        assert m.SmokeLock(b).acquire() is False
        with services._quiet() as nested:
            nested()  # Recheck, not a second acquisition of generation or FairSlot.
        observed.append(True)
        return status

    monkeypatch.setattr(host, "_purge_pass", purge)
    forbidden = Mock(side_effect=AssertionError("no provision or business dispatch on purge"))
    for name in ("_reconcile", "_mapped_recording", "_dispatch"):
        monkeypatch.setattr(host, name, forbidden)
    result = host.run(serve=False, stop=Event(), report=lambda *_: None)
    assert result.status == ("purge_failed" if status == "failed" else "done")
    assert observed == [True] and not forbidden.called and genesis.called
    assert_flock(b.smoke_path, held=False)
    assert_flock(slot_path / "slot.lock", held=False)
