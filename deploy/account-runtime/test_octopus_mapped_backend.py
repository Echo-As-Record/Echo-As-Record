"""Concrete backend tests: real protected files/pipes and synthetic metadata.

No Docker, systemd, PostgreSQL, namespace, GPU, real credentials or
production state. Selected tests use real loopback HTTP and child processes;
mapped UID metadata is simulated explicitly;
passing these tests is NOT live API-view or kernel acceptance.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import threading
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_api.private_settings import PrivateSettingsFile
from ear_contracts import SemanticRecord, new_id
from ear_extraction.demo import fixture_registry
from ear_storage_client import Context, Create, MemoryStorage
from pydantic import SecretStr

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_backend as m
    import octopus_mapped_services as services
    from managed_directory_client import ManagedDirectoryClient
    from mapped_layout_client import MappedLayoutClient
    from provision_accounts import HostInventory, Lane, Plan, Recording, UnknownOutcome
finally:
    sys.path.pop(0)

REAL_POPEN = subprocess.Popen
STOCK_HTTP = m.local.LocalLaneBackend._verify_http
CANARY = "SYNTHETIC_PRIVATE_ERROR"
RULE = "01900000-0000-7000-8000-000000000001"


def forbidden(*args, **kwargs):
    raise AssertionError("live operation forbidden")


@pytest.fixture(autouse=True)
def no_live_operations(monkeypatch):
    for name in (
        "_broker_target",
        "_broker",
        "_database",
        "_identities",
        "_notes_rule",
        "_command",
    ):
        monkeypatch.setattr(m.local, name, forbidden)
    monkeypatch.setattr(m.local.LocalLaneBackend, "__call__", forbidden)
    monkeypatch.setattr(m.local.LocalLaneBackend, "resume", forbidden)
    monkeypatch.setattr(m.launcher.Linux, "__init__", forbidden)
    monkeypatch.setattr(m.subprocess, "Popen", forbidden)
    monkeypatch.setattr(m.local.LocalLaneBackend, "_verify_http", staticmethod(forbidden))
    monkeypatch.setattr(m.local, "RemoteStorageClient", forbidden)


def pin(ino, uid=110000, mode=0o700, *, immutable=False):
    return m.launcher.InodePin(
        7,
        ino,
        uid,
        uid,
        stat.S_IFDIR | mode,
        10 if immutable else None,
        20 if immutable else None,
        4096 if immutable else None,
    )


@pytest.fixture
def wiring(tmp_path, monkeypatch):
    roots = {}
    for name in ("control", "directory", "policy", "registry", "resources", "socket"):
        roots[name] = tmp_path / name
        roots[name].mkdir(mode=0o700)
    inv = HostInventory(
        account_directory_file=roots["directory"] / "accounts.json",
        managed_runtime_directory=roots["registry"],
        managed_runtime_resources_directory=roots["control"],
        policy_root=roots["policy"],
        public_origin="http://127.0.0.1:18787",
        postgres_admin_dsn=SecretStr("synthetic-not-a-dsn"),
        nats_image="sha256:" + "a" * 64,
        approved_model_base_urls=("https://synthetic.invalid/v1",),
        recording=Recording(
            adapter_version="ear-native/0.1.0+synthetic",
            launcher_argv=("/unused/host-recognize", "--never-used"),
            ffmpeg_path="/unused/host-ffmpeg",
            ffprobe_path="/unused/host-ffprobe",
        ),
        nats_docker_mode="octopus-rootless",
        storage_socket_root=roots["socket"],
        api_host_uid=110000,
    )
    attested = Mock(return_value=None)
    layout = MappedLayoutClient(
        inv,
        roots["resources"],
        (sys.executable, "-I", "-B", "/trusted/layout.py"),
        tmp_path / "api.json",
        Mock(return_value=True),
        Mock(return_value=True),
    )
    directory = ManagedDirectoryClient((sys.executable, "-I", "-B", "/trusted/directory.py"))
    pins = {name: pin(index + 100) for index, name in enumerate(m._PINS)}
    root_paths = {name: roots[name] for name in m._ROOTS}

    def global_spec(op):
        binds = tuple(
            m.launcher.DirectoryBind(
                str(root_paths[name]),
                f"/ear-c32/{name}",
                pins[name],
                name != "resources" or op != "service_prepare",
            )
            for name in m._ROOTS
        )
        return m.launcher.LaunchSpec(op, None, (), m._WORKER, (), binds)

    base = m.launcher.AssemblyConfig(
        1,
        sys.executable,
        str(HERE / "octopus_mapped_launcher.py"),
        str(tmp_path / "reviewed-rootfs"),
        pin(900, 1000, 0o755, immutable=True),
        "/usr/bin/python3",
        5,
        600,
        True,
        True,
        tuple(global_spec(op) for op in ("service_prepare", "service_verify")),
    )
    path = tmp_path / "assembly.json"
    m.write_fixed(path, m._encode(asdict(base)))
    # load_assembly's protected host1000 gate is deployment-only; keep its REAL
    # strict JSON/dataclass decoder and the REAL protected host file reader.
    monkeypatch.setattr(
        m.launcher,
        "_protected_bytes",
        lambda value, **kw: _read_private(Path(value)),
    )
    backend = m.OctopusMappedBackend(inv, assembly_path=path, attest=attested, layout=layout)
    root = roots["control"] / "alice"
    root.mkdir(mode=0o700)
    plan = Plan(
        subject="alice",
        claim="b" * 24,
        fingerprint=m._mapped_fingerprint(inv, roots["resources"]),
        binding_token="b" * 43,
        pg_password="p" * 43,
        nats_token="n" * 43,
        storage_port=18001,
        gateway_port=18002,
        nats_port=18003,
    )
    lane = Lane(plan, root)
    m.write_document(root / "plan.json", plan.model_dump(mode="json"))
    entries = {
        name: {"id": new_id(), "token": char * 43}
        for name, char in (
            ("api_user", "a"),
            ("recording", "r"),
            ("extraction", "e"),
            ("llm_gateway", "g"),
        )
    }
    native = tmp_path / "native"
    native.mkdir(mode=0o700)
    fd = os.open(native, os.O_RDONLY | os.O_DIRECTORY)
    original_fstat = os.fstat

    next_inode = [500]

    def fstat(value):
        if value == fd:
            return SimpleNamespace(
                st_dev=8,
                st_ino=next_inode[0],
                st_uid=1000,
                st_gid=1000,
                st_mode=stat.S_IFDIR | 0o711,
            )
        return original_fstat(value)

    @contextmanager
    def native_chain(source, **kwargs):
        next_inode[0] = 500 + [s for s, _ in m.launcher._RECORDING_BINDS].index(source)
        yield fd

    monkeypatch.setattr(m.launcher, "_open_chain", native_chain)
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(m.os, "fstat", fstat)
    yield SimpleNamespace(
        backend=backend,
        inventory=inv,
        layout=layout,
        directory=directory,
        lane=lane,
        base=base,
        path=path,
        pins=pins,
        entries=entries,
        attest=attested,
    )
    os.close(fd)


def _read_private(path):
    store = PrivateSettingsFile(path, 256 * 1024, "synthetic", trusted_parents=True)
    with store.locked(write=False) as fd:
        return store.read(fd)


def save_assembly(w):
    config = w.backend._assembly(w.lane, w.pins)
    m.write_fixed(w.lane.root / m._ASSEMBLY, m._encode(asdict(config)))
    return config


def save_ready(w):
    assembly = save_assembly(w)
    marker = m._marker(w.lane, assembly)
    for name in (m._INTENT, m._STARTED, m._READY):
        m.write_document(w.lane.root / name, marker)
    return assembly


def response(w, op="verify"):
    return {
        "status": "prepared" if op == "prepare" else "verified",
        "pins": {name: [p.dev, p.ino, 10001, 10001, p.mode] for name, p in w.pins.items()},
    }


def test_constructor_and_every_check_attests_exact_objects(wiring):
    w = wiring
    for _ in range(2):
        assert w.backend.check_launches(w.inventory, w.directory, w.layout) is True
    assert w.attest.call_count == 2
    assert w.backend.services.unit(w.lane) == w.lane.plan.name + "_storage.service"
    assert isinstance(w.backend.services, m.local.SystemdServices)
    assert "octopus_mapped_services.py" in w.backend.services.argv(w.lane)[4]
    assert "provision_lane.py" not in " ".join(w.backend.services.argv(w.lane))
    with pytest.raises(UnknownOutcome):
        w.backend.check_launches(w.inventory.model_copy(), w.directory, w.layout)
    with pytest.raises(UnknownOutcome):
        w.backend.check_launches(w.inventory, w.directory, replace(w.layout))
    assert w.attest.call_count == 4
    w.attest.side_effect = RuntimeError(CANARY)
    with pytest.raises(UnknownOutcome) as error:
        w.backend.check_launches(w.inventory, w.directory, w.layout)
    assert CANARY not in str(error.value)


@pytest.mark.parametrize("field,value", [("api_host_uid", 10001), ("nats_docker_mode", "system")])
def test_constructor_refuses_wrong_mapping_or_mode(wiring, field, value):
    w = wiring
    with pytest.raises(UnknownOutcome):
        m.OctopusMappedBackend(
            w.inventory.model_copy(update={field: value}),
            assembly_path=w.path,
            attest=w.attest,
            layout=w.layout,
        )


def test_configuration_and_real_assembly_roundtrip_without_private_reads(wiring):
    w = wiring
    config = w.backend._configuration(w.lane, w.entries, RULE)
    assert config.recording["launcher_argv"] == [m._SHIMS[2]]
    assert "offline_sockets" not in config.recording
    assert config.recording["spool_root"] == "/ear-c32/spool"
    assert config.extraction["max_jobs_per_tick"] == config.extraction["max_events_per_tick"] == 1
    assert config.extraction["consumer"] == "extraction.jobs"
    assert config.extraction["managed_recording_notes"]["rule_id"] == RULE
    assert len(config.writer) == 6 and config.writer["storage_token"] == "g" * 43
    assembly = save_assembly(w)
    path = w.lane.root / m._ASSEMBLY
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert m.launcher.load_assembly(path) == assembly
    assert replace(assembly, launches=w.base.launches) == w.base
    assert len(assembly.launches) == 4
    recording = assembly.select("recording", "alice")
    assert recording.entrypoint == m._RECORDING and len(recording.binds) == 8
    assert [b.read_only for b in recording.binds] == [
        True,
        True,
        True,
        False,
        False,
        False,
        True,
        True,
    ]
    for bind in recording.binds[-2:]:
        assert (
            bind.recording_socket and bind.pin.uid == 1000 and stat.S_IMODE(bind.pin.mode) == 0o711
        )
    extraction = assembly.select("service_verify", "alice", ("extraction",))
    assert extraction.entrypoint == m._EXTRACTION and extraction.arguments == ("alice",)
    assert len(extraction.binds) == 3
    normal = assembly.select("gateway", "alice")
    assert {(b.target, b.read_only) for b in normal.binds} == {
        ("/ear-c32/profile", True),
        ("/ear-c32/journal", False),
        ("/ear-c32/writer", True),
    }
    assert assembly.select("gateway", "alice", ("--initialize",)).binds == normal.binds
    with pytest.raises(ValueError):
        assembly.select("service_prepare")
    encoded = path.read_bytes()
    assert all(entry["token"].encode() not in encoded for entry in w.entries.values())
    assert not any((w.lane.root / name).exists() for name in ("spool", "gateway", "recording.json"))
    assert not (w.layout.resource_root / "alice").exists()  # not even host-created


def test_fresh_service_assembly_never_inspects_recording_or_returns_work(wiring, monkeypatch):
    w = wiring
    w.backend.fresh_network = True  # Selected by generation-owned binding v2 in assemble().
    accessed = Mock(side_effect=AssertionError("legacy RPC endpoint inspected"))
    monkeypatch.setattr(m.launcher, "_open_chain", accessed)
    assembly = save_ready(w)
    assert {(s.operation, s.subject, s.extra_argv) for s in assembly.launches} == {
        ("gateway", "alice", ()),
        ("gateway", "alice", ("--initialize",)),
    }
    assert {b.target for s in assembly.launches for b in s.binds} == {
        "/ear-c32/profile",
        "/ear-c32/journal",
        "/ear-c32/writer",
    }
    path = w.lane.root / m._ASSEMBLY
    for op, extra in [("recording", ()), ("service_verify", ("extraction",))]:
        with pytest.raises(ValueError):
            m.launcher.build_argv(path, op, "alice", extra_argv=extra)
    monkeypatch.setattr(w.backend, "_worker", lambda *a: w.pins)
    assert w.backend._verify_assembly(w.lane, w.entries, RULE) == assembly
    with pytest.raises(UnknownOutcome):
        w.backend.verify_ready(w.lane, accessed)
    accessed.assert_not_called()
    assert (
        w.backend._configuration(w.lane, w.entries, RULE).recording["adapter_version"]
        == w.inventory.recording.adapter_version
    )


def test_fresh_never_adopts_immutable_old_lane_with_worker_selectors(wiring, monkeypatch):
    w = wiring
    old = save_ready(w)
    w.backend.fresh_network = True
    monkeypatch.setattr(w.backend, "_worker", lambda *args: w.pins)
    monkeypatch.setattr(
        m.launcher, "_open_chain", Mock(side_effect=AssertionError("legacy endpoint inspected"))
    )
    with pytest.raises(UnknownOutcome):
        w.backend._verify_assembly(w.lane, w.entries, RULE)
    assert m.launcher.load_assembly(w.lane.root / m._ASSEMBLY) == old


def test_worker_uses_global_selector_expected_configuration_and_numeric_pins(wiring, monkeypatch):
    w = wiring
    calls = []

    def exchange(argv, frame):
        request = m.WorkerRequest.model_validate_json(frame)
        assert argv == m.launcher.build_argv(w.path, "service_prepare")
        assert request.op == "prepare" and request.subject == "alice"
        assert request.claim == w.lane.plan.claim
        assert request.configuration == w.backend._configuration(w.lane, w.entries, RULE)
        assert "r" * 43 not in " ".join(argv)
        calls.append(request)
        return response(w, "prepare")

    monkeypatch.setattr(m, "_helper_exchange", exchange)
    pins = w.backend._worker(w.lane, "prepare", w.backend._configuration(w.lane, w.entries, RULE))
    assert pins == w.pins and len(calls) == 1


@pytest.mark.parametrize(
    "damage", ["uid", "gid", "mode", "bool", "alias", "missing", "root", "status", "extra"]
)
def test_bad_worker_pins_never_create_assembly(wiring, monkeypatch, damage):
    w = wiring
    reply = response(w)
    values = reply["pins"]["scratch"]
    if damage in {"uid", "gid", "mode", "bool"}:
        values[{"uid": 2, "gid": 3, "mode": 4, "bool": 0}[damage]] = {
            "uid": 110000,
            "gid": 0,
            "mode": stat.S_IFDIR | 0o755,
            "bool": True,
        }[damage]
    elif damage == "alias":
        reply["pins"]["scratch"] = reply["pins"]["spool"]
    elif damage == "missing":
        del reply["pins"]["blobs"]
    elif damage == "root":
        reply["pins"]["directory"][1] += 1
    elif damage == "status":
        reply["status"] = "ready"
    else:
        reply["diagnostic"] = CANARY
    monkeypatch.setattr(m, "_helper_exchange", lambda *args: reply)
    with pytest.raises(UnknownOutcome):
        w.backend._worker(w.lane, "verify", w.backend._configuration(w.lane, w.entries, RULE))
    assert not (w.lane.root / m._ASSEMBLY).exists()


@pytest.mark.parametrize("generation", [False, True])
def test_provision_stock_host_helpers_and_order_only(wiring, monkeypatch, generation):
    w = wiring
    events = []
    backend = w.backend
    monkeypatch.setattr(backend, "_gateway_verification", lambda *a: nullcontext())
    monkeypatch.setattr(backend, "_socket_spec", lambda lane, **kw: events.append("socket"))
    target = SimpleNamespace(mode="octopus-rootless")
    monkeypatch.setattr(m.local, "_broker_target", lambda mode: target)
    if generation:
        backend.fresh_network = True
        backend._selected_broker = lambda: target

        def network(resources, *, register=False, fresh=False):
            assert fresh and resources == w.inventory.managed_runtime_resources_directory

        monkeypatch.setattr(m, "network_guard", network)
        monkeypatch.setattr(
            m.launcher, "_open_chain", Mock(side_effect=AssertionError("legacy RPC access"))
        )

    def broker(inv, lane, check, **kwargs):
        assert lane.plan.fingerprint == inv.fingerprint()
        assert lane.plan.model_copy(update={"fingerprint": w.lane.plan.fingerprint}) == w.lane.plan
        assert lane.root == w.lane.root and kwargs["target"] is target
        events.append("broker")

    monkeypatch.setattr(m.local, "_broker", broker)
    monkeypatch.setattr(m.local, "_database", lambda *a: events.append("db") or "synthetic-dsn")
    monkeypatch.setattr(m.local, "_identities", lambda *a: events.append("identities") or w.entries)
    monkeypatch.setattr(m.local, "_notes_rule", lambda *a: events.append("notes") or RULE)

    def worker(argv, frame):
        request = m.WorkerRequest.model_validate_json(frame)
        assert request.op == "prepare"
        events.append("prepare")
        return response(w, "prepare")

    monkeypatch.setattr(m, "_helper_exchange", worker)
    monkeypatch.setattr(
        backend, "services", Mock(side_effect=lambda lane: events.append("storage"))
    )

    def gateway(lane):
        marker = m._marker(lane, m.launcher.load_assembly(lane.root / m._ASSEMBLY))
        assert m.read_document(lane.root / m._INTENT) == marker
        m.write_document(lane.root / m._STARTED, marker)
        events.append("gateway")

    monkeypatch.setattr(backend, "gateway_services", gateway)
    monkeypatch.setattr(backend, "_verify_http", lambda *a: events.append("http"))
    monkeypatch.setattr(backend, "_verify_socket", lambda *a: events.append("socket-owner"))

    class Remote:
        def __init__(self, token, origin, **kwargs):
            assert token == w.entries["extraction"]["token"] and origin == w.lane.plan.storage_url

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def subscribe(self, consumer, callback):
            assert consumer == "extraction.jobs"
            events.append("register")

    monkeypatch.setattr(m.local, "RemoteStorageClient", Remote)
    monkeypatch.setattr(MappedLayoutClient, "verify", lambda self, plan: events.append("layout"))
    check = Mock()
    result = backend(w.lane, check)
    assert result == m.VerifiedLane(w.entries["api_user"]["token"])
    assert [e for e in events if e != "socket"] == [
        "broker",
        "db",
        "identities",
        "notes",
        "prepare",
        "storage",
        "gateway",
        "http",
        "socket-owner",
        "register",
        "socket-owner",
        "layout",
    ]
    assert check.call_count >= 10
    saved_plan = m.read_document(w.lane.root / "plan.json")
    assert saved_plan is not None and saved_plan["fingerprint"] == w.lane.plan.fingerprint
    backend._ready_receipts(w.lane, m.launcher.load_assembly(w.lane.root / m._ASSEMBLY))


def test_storage_listener_belongs_to_new_storage_unit(wiring, monkeypatch):
    w = wiring
    spec = Mock()
    spec.listener_pid.return_value = 12345
    monkeypatch.setattr(w.backend, "_socket_spec", lambda lane: spec)
    command = Mock(return_value=SimpleNamespace(returncode=0, stdout="MainPID=12345\n"))
    monkeypatch.setattr(m.local, "_command", command)
    w.backend._verify_socket(w.lane, None)
    assert command.call_args.args[0][-1].endswith("_storage.service")
    command.return_value.stdout = "MainPID=54321\n"
    with pytest.raises(UnknownOutcome):
        w.backend._verify_socket(w.lane, None)


def stub_resume(w, monkeypatch, *, bad=None):
    events = []
    b = w.backend
    monkeypatch.setattr(b, "_gateway_verification", lambda *a: nullcontext())
    monkeypatch.setattr(b, "_socket_spec", lambda *a, **k: None)
    monkeypatch.setattr(m.local, "_broker_target", lambda mode: SimpleNamespace(mode=mode))

    def database(inv, lane, check, *, resume):
        assert resume is True
        events.append("db-readonly")
        return "synthetic-dsn"

    def identities(dsn, lane, check, *, resume):
        assert resume is True
        events.append("identities-readonly")
        return w.entries

    monkeypatch.setattr(m.local, "_database", database)
    monkeypatch.setattr(m.local, "_identities", identities)
    m.write_document(w.lane.root / "services.json", b._services_document("synthetic-dsn"))
    m.write_document(w.lane.root / "managed-notes-rule.json", {"rule_id": RULE})
    memory = MemoryStorage(fixture_registry())
    writer = memory.client("extraction")
    writer.write(
        [Create("rule", RULE, m.local._DEFAULT_NOTES_RULE.model_dump(mode="json"))],
        Context.system(),
    ).check()
    rule = writer.get(RULE)
    assert isinstance(rule, SemanticRecord)
    if bad == "rule":
        rule = rule.model_copy(update={"writer": "other"})
    monkeypatch.setattr(
        m.local,
        "StorageService",
        lambda dsn: SimpleNamespace(
            client=lambda token: SimpleNamespace(get=lambda identity: rule)
        ),
    )
    principal = SimpleNamespace(id=w.entries["extraction"]["id"])
    monkeypatch.setattr(m.local, "authenticate", lambda *args: principal)
    monkeypatch.setattr(m.local, "registry_from_db", lambda conn: object())
    filters = ["synthetic.data_changed", "synthetic.reevaluation_requested"]
    monkeypatch.setattr(m.local, "approved_filters", lambda *args: filters)
    config = {
        "start_seq": 1,
        "filters": filters,
        "from_beginning": False,
        "event_types": ["data_changed", "reevaluation_requested"],
    }
    if bad == "start":
        config["start_seq"] = True
    if bad == "filters":
        config["filters"] = ["wrong"]
    broker = m.local.relay_config(w.lane)
    row = (
        principal.id,
        "extraction",
        "c_" + "a" * 48,
        json.dumps(config),
        broker.destination,
        True,
        True,
    )
    if bad == "consumer":
        row = ("wrong", *row[1:])
    if bad == "durable":
        row = (*row[:2], "wrong", *row[3:])

    @contextmanager
    def connection(dsn):
        yield SimpleNamespace(execute=lambda query, args: SimpleNamespace(fetchone=lambda: row))

    monkeypatch.setattr(m.local, "connection", connection)
    monkeypatch.setattr(
        m.local, "_broker", lambda *a, **kw: events.append(("broker", kw["consumer"]))
    )
    monkeypatch.setattr(MappedLayoutClient, "verify", lambda self, plan: events.append("layout"))
    monkeypatch.setattr(m, "_helper_exchange", lambda argv, frame: response(w))
    monkeypatch.setattr(b, "_verify_http", lambda *a: events.append("http"))
    monkeypatch.setattr(b, "_verify_socket", lambda *a: events.append("socket-owner"))
    return events


def test_resume_and_ready_only_readonly_checks_and_exact_fixed_work(wiring, monkeypatch):
    w = wiring
    save_ready(w)
    events = stub_resume(w, monkeypatch)
    monkeypatch.setattr(w.backend, "services", lambda lane: events.append("storage"))
    monkeypatch.setattr(w.backend, "gateway_services", lambda lane: events.append("gateway-normal"))
    assert w.backend.resume(w.lane, lambda: None) == m.VerifiedLane("a" * 43)
    assert events[-4:] == ["storage", "gateway-normal", "http", "socket-owner"]
    work = w.backend.verify_ready(w.lane, lambda: None)
    assert work.recording_argv == m.launcher.build_argv(
        w.lane.root / m._ASSEMBLY, "recording", "alice"
    )
    observed = []
    monkeypatch.setattr(
        m.mapped_extraction,
        "call_lane",
        lambda fixed, stop, permit: observed.append(fixed) or False,
    )
    assert work.extraction_tick(threading.Event(), lambda: True) is False
    assert observed == [
        m.launcher.build_argv(w.lane.root / m._ASSEMBLY, "service_verify", "alice", ("extraction",))
    ]
    for status, expected in (
        ("ready", m.Readiness.READY),
        ("disabled", m.Readiness.DISABLED),
        ("unknown", m.Readiness.UNKNOWN),
    ):
        monkeypatch.setattr(m, "_helper_exchange", lambda *a, status=status: {"status": status})
        assert work.recording_probe() is expected
    assert events.count("gateway-normal") == 1  # verify_ready never starts a service.


@pytest.mark.parametrize("bad", ["rule", "consumer", "durable", "start", "filters"])
def test_resume_rejects_changed_notes_and_consumer_readonly(wiring, monkeypatch, bad):
    w = wiring
    save_ready(w)
    events = stub_resume(w, monkeypatch, bad=bad)
    with pytest.raises(UnknownOutcome):
        w.backend.verify_ready(w.lane, lambda: None)
    assert not any(isinstance(e, tuple) for e in events)


@pytest.mark.parametrize("bad", ["missing-ready", "configuration", "assembly", "pins"])
def test_verify_ready_never_adopts_changed_configuration_or_receipts(wiring, monkeypatch, bad):
    w = wiring
    save_ready(w)
    stub_resume(w, monkeypatch)
    if bad == "missing-ready":
        (w.lane.root / m._READY).unlink()
    elif bad == "assembly":
        data = json.loads((w.lane.root / m._ASSEMBLY).read_bytes())
        data["network_ino"] += 1
        (w.lane.root / m._ASSEMBLY).write_bytes(m._encode(data))
    elif bad == "pins":
        reply = response(w)
        reply["pins"]["gateway-journal"][1] += 1000
        monkeypatch.setattr(m, "_helper_exchange", lambda *a: reply)
    else:

        def exchange(argv, frame):
            request = m.WorkerRequest.model_validate_json(frame)
            assert request.configuration == w.backend._configuration(w.lane, w.entries, RULE)
            return {"status": "unknown"}  # helper refused changed saved config

        monkeypatch.setattr(m, "_helper_exchange", exchange)
    with pytest.raises(UnknownOutcome):
        w.backend.verify_ready(w.lane, lambda: None)


@pytest.mark.parametrize("kind", ["storage", "gateway"])
def test_independent_units_have_non_killing_stop_properties(wiring, monkeypatch, kind):
    w = wiring
    host = m.StorageServices() if kind == "storage" else m.GatewayServices()
    seen = []

    def command(argv):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout="LoadState=not-found\n")

    monkeypatch.setattr(m.local, "_command", command)
    host(w.lane)
    run = seen[1]
    assert "--property=KillMode=process" in run
    assert "--property=TimeoutStopSec=infinity" in run
    assert "--property=SendSIGKILL=no" in run
    assert f"--property=RestartSec={m._RESTART_SECONDS}s" in run
    assert f"--property=StartLimitIntervalSec={m._START_LIMIT_SECONDS}" in run
    assert "--property=StartLimitBurst=3" in run
    assert m._RESTART_SECONDS > m._START_LIMIT_SECONDS
    # Automatic retries cannot accumulate within one start-limit window, even
    # if a conflicting listener/TIME_WAIT persists across many failures.
    starts = [i * m._RESTART_SECONDS for i in range(10)]
    assert all(sum(t - m._START_LIMIT_SECONDS < s <= t for s in starts) == 1 for t in starts)
    assert ("--property=NoNewPrivileges=" + ("yes" if kind == "storage" else "no")) in run
    assert f"_{kind}.service" in host.unit(w.lane)
    assert "--initialize" not in host.argv(w.lane)
    assert "provision_lane.py" not in " ".join(run)
    assert ("--gateway" in run) is (kind == "gateway")


def test_wrapper_spends_initialize_once_and_discards_output(wiring, monkeypatch, capsys):
    w = wiring
    config = save_assembly(w)
    marker = m._marker(w.lane, config)
    m.write_document(w.lane.root / m._INTENT, marker)
    seen = []
    proof = {"version": 1, "subject": "alice", "pid": 2, "journal_device": 7, "journal_inode": 900}
    monkeypatch.setattr(m, "_find_gateway", lambda *a: {"pid": 34567, "startticks": 500})
    original = m._replace_live

    def publish(root, live, **kwargs):
        original(root, live, **kwargs)
        if live["proof"] is not None:
            assert live["proof"] == proof and live["marker"] == marker
            assert live["wrapper"]["pid"] == os.getpid()
            handler = signal.getsignal(signal.SIGTERM)
            assert callable(handler)
            handler(signal.SIGTERM, None)

    monkeypatch.setattr(m, "_replace_live", publish)

    def popen(argv, **kw):
        assert m.read_document(w.lane.root / m._STARTED) == marker
        live = m._read_live(w.lane.root)
        assert live is not None and live["proof"] is None
        assert kw["stdin"] == kw["stdout"] == subprocess.PIPE
        assert kw["stderr"] == subprocess.DEVNULL and kw["env"] == {}
        assert "timeout" not in kw
        seen.append(argv)
        script = (
            f"import os; os.write(1, {m._encode(proof)!r}); "
            f"assert os.read(0, 6) == {m.launcher.GATEWAY_STOP!r}; "
            f"os.write(1, {m.launcher.GATEWAY_STOPPED!r})"
        )
        return REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kw)

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    assert m.gateway_wrapper(w.lane.root) == 0
    assert seen[0][-1] == "--initialize"
    assert m.gateway_wrapper(w.lane.root) == 0
    assert seen[1][-1] == "alice"
    m.write_document(w.lane.root / m._READY, marker)
    assert m.gateway_wrapper(w.lane.root) == 0
    assert seen[2] == seen[1]
    assert m._read_live(w.lane.root) is None
    assert capsys.readouterr() == ("", "")


def test_lost_popen_result_never_replays_initialize(wiring, monkeypatch):
    w = wiring
    config = save_assembly(w)
    m.write_document(w.lane.root / m._INTENT, m._marker(w.lane, config))
    launch = Mock(side_effect=OSError(CANARY))
    monkeypatch.setattr(m.subprocess, "Popen", launch)
    assert m.gateway_wrapper(w.lane.root) == 1
    assert launch.call_args.args[0][-1] == "--initialize"
    assert m.gateway_wrapper(w.lane.root) == 1
    assert launch.call_args.args[0][-1] == "alice"


def test_gateway_lock_excludes_another_wrapper_not_receipt_readers(wiring):
    w = wiring
    save_ready(w)
    with m._gateway_lock(w.lane.root):
        assert m.read_document(w.lane.root / m._READY) is not None
        assert m.gateway_wrapper(w.lane.root) == 1
    assert (w.lane.root / "gateway-wrapper.lock").exists()


@pytest.mark.parametrize("missing", [m._INTENT, m._STARTED])
def test_missing_ready_lane_fences_never_reinitialize(wiring, missing):
    w = wiring
    save_ready(w)
    (w.lane.root / missing).unlink()
    assert m.gateway_wrapper(w.lane.root) == 1


@pytest.mark.parametrize("signum", m._SIGNALS)
def test_gateway_signal_waits_without_timeout_forward_or_kill(wiring, monkeypatch, signum):
    w = wiring
    save_ready(w)
    previous_handler = signal.signal(signum, signal.SIG_DFL)
    previous = {s: signal.getsignal(s) for s in m._SIGNALS}
    children = []

    def popen(*args, **kw):
        script = (
            f"import os,time; assert os.read(0, 6) == {m.launcher.GATEWAY_STOP!r}; "
            f"time.sleep(.03); os.write(1, {m.launcher.GATEWAY_STOPPED!r})"
        )
        child = REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kw)
        child.kill = child.terminate = child.send_signal = forbidden
        children.append(child)
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)  # Stop before Popen returns ownership.
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    assert m.gateway_wrapper(w.lane.root) == 0  # Early stop need not publish a ready proof.
    assert children[0].returncode == 0
    assert m._read_live(w.lane.root) is None
    assert {s: signal.getsignal(s) for s in m._SIGNALS} == previous
    signal.signal(signum, previous_handler)


def test_real_private_helper_pipe_bounded_and_sanitized(monkeypatch, capsys):
    monkeypatch.setattr(m.subprocess, "Popen", REAL_POPEN)
    script = (
        "import json,sys; d=json.load(sys.stdin); "
        "print(json.dumps({'status':'verified','size':len(d['private'])}))"
    )
    reply = m._helper_exchange(
        (sys.executable, "-I", "-B", "-c", script), m._encode({"private": CANARY})
    )
    assert reply == {"status": "verified", "size": len(CANARY)}
    for script in (
        f"print({CANARY!r} * 10000)",
        f"import sys; print({CANARY!r}); sys.exit(1)",
        'print(\'{"status":"ready","status":"verified"}\')',
    ):
        with pytest.raises(UnknownOutcome) as error:
            m._helper_exchange((sys.executable, "-I", "-B", "-c", script), b"{}\n")
        assert CANARY not in str(error.value)
    assert capsys.readouterr() == ("", "")


def test_real_gateway_wrapper_pipe_joins_child_and_stock_journal_restart(
    wiring, monkeypatch, tmp_path, capsys
):
    w = wiring
    config = save_assembly(w)
    marker = m._marker(w.lane, config)
    m.write_document(w.lane.root / m._INTENT, marker)
    journal = tmp_path / "synthetic-journal"
    journal.mkdir(mode=0o700)
    seen = []
    script = """
import pathlib, sys
sys.path.insert(0, sys.argv[1])
from octopus_mapped_services import open_journal
root = pathlib.Path(sys.argv[2])
try:
    with open_journal(root, 'alice', initialize=sys.argv[3]=='first'):
        print('SYNTHETIC_PRIVATE_ERROR', flush=True)
except Exception:
    raise SystemExit(1)
"""

    def popen(argv, **kwargs):
        first = argv[-1] == "--initialize"
        seen.append(first)
        return REAL_POPEN(
            (
                sys.executable,
                "-B",
                "-c",
                script,
                str(HERE),
                str(journal),
                "first" if first else "normal",
            ),
            **kwargs,
        )

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    assert m.gateway_wrapper(w.lane.root) == 1
    assert m._read_live(w.lane.root) is None  # Journal alone is NOT a listening proof.
    original_inode = (journal / "journal.sqlite3").stat().st_ino
    assert m.gateway_wrapper(w.lane.root) == 1
    assert (journal / "journal.sqlite3").stat().st_ino == original_inode
    assert seen == [True, False]
    # Even a completely emptied directory is NOT fresh permission on restart.
    for file in journal.iterdir():
        file.unlink()
    assert m.gateway_wrapper(w.lane.root) == 1
    assert not list(journal.iterdir()) and seen == [True, False, False]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("damage", ["entrypoint", "bind-source", "rw", "arguments", "pin-mismatch"])
def test_global_worker_registration_is_not_an_arbitrary_command(wiring, damage):
    w = wiring
    prepare, verify = w.base.launches
    if damage == "entrypoint":
        prepare = replace(prepare, entrypoint="/opt/ear-c32/unreviewed.py")
    elif damage == "arguments":
        prepare = replace(prepare, arguments=("unexpected",))
    else:
        bind, *rest = prepare.binds
        if damage == "bind-source":
            bind = replace(bind, source="/other/resources")
        elif damage == "rw":
            bind = replace(bind, read_only=True)
        else:
            bind = replace(bind, pin=replace(bind.pin, ino=9999))
        prepare = replace(prepare, binds=(bind, *rest))
    w.path.write_bytes(m._encode(asdict(replace(w.base, launches=(prepare, verify)))))
    with pytest.raises(UnknownOutcome):
        w.backend.check_launches(w.inventory, w.directory, w.layout)
    w.attest.assert_called_once()


@pytest.mark.parametrize("method", ["__call__", "resume", "verify_ready"])
def test_lifecycle_veto_precedes_every_backend_flow(wiring, method):
    w = wiring
    before = {p.name: p.read_bytes() for p in w.lane.root.iterdir()}

    def veto():
        raise m.local.UnknownOutcome("synthetic veto")

    with pytest.raises(UnknownOutcome, match="synthetic veto"):
        getattr(w.backend, method)(w.lane, veto)
    assert {p.name: p.read_bytes() for p in w.lane.root.iterdir()} == before
    w.attest.assert_not_called()


@pytest.mark.parametrize(
    "damage",
    [
        "stop-mode",
        "timeout",
        "sigkill",
        "deactivating",
        "argv",
        "restart",
        "restart-delay",
        "limit-window",
        "limit-burst",
    ],
)
def test_loaded_unit_conflicts_are_not_reused_or_restarted(wiring, monkeypatch, damage):
    w = wiring
    host = m.GatewayServices()
    label = "Ear mapped C32 " + w.lane.plan.claim + " gateway.service"
    fields = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "Description": label,
        "Transient": "yes",
        "DropInPaths": "",
        "KillMode": "process",
        "TimeoutStopUSec": "infinity",
        "SendSIGKILL": "no",
        "NoNewPrivileges": "no",
        "Restart": "on-failure",
        "RestartUSec": "1min 5s",
        "StartLimitIntervalUSec": "1min",
        "StartLimitBurst": "3",
    }
    if damage == "stop-mode":
        fields["KillMode"] = "control-group"
    elif damage == "timeout":
        fields["TimeoutStopUSec"] = "20s"
    elif damage == "sigkill":
        fields["SendSIGKILL"] = "yes"
    elif damage == "deactivating":
        fields["ActiveState"] = "deactivating"
    elif damage in {"restart", "restart-delay", "limit-window", "limit-burst"}:
        key, value = {
            "restart": ("Restart", "no"),
            "restart-delay": ("RestartUSec", "2s"),
            "limit-window": ("StartLimitIntervalUSec", "2min"),
            "limit-burst": ("StartLimitBurst", "1"),
        }[damage]
        fields[key] = value
    commands = Mock(
        return_value=SimpleNamespace(
            returncode=0, stdout="\n".join(f"{k}={v}" for k, v in fields.items())
        )
    )
    monkeypatch.setattr(m.local, "_command", commands)
    verify = Mock(
        side_effect=UnknownOutcome("synthetic changed argv") if damage == "argv" else None
    )
    monkeypatch.setattr(host, "_verify_unit", verify)
    with pytest.raises(UnknownOutcome):
        host(w.lane)
    assert commands.call_count == 1  # no create/start/stop/kill follows a conflict


def test_real_helper_deadline_is_unknown_but_still_joins_no_kill(monkeypatch):
    monkeypatch.setattr(m.subprocess, "Popen", REAL_POPEN)
    monkeypatch.setattr(m, "_HELPER_TIMEOUT", 0.02)
    seen = []

    def popen(*args, **kwargs):
        proc = REAL_POPEN(*args, **kwargs)
        proc.kill = forbidden
        proc.terminate = forbidden
        proc.send_signal = forbidden
        seen.append(proc)
        return proc

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    script = (
        'import sys,time; sys.stdin.buffer.read(); time.sleep(.1); print(\'{"status":"verified"}\')'
    )
    with pytest.raises(UnknownOutcome):
        m._helper_exchange((sys.executable, "-I", "-B", "-c", script), b"{}\n")
    assert len(seen) == 1 and seen[0].returncode is not None


def test_oversized_request_fails_before_any_child():
    with pytest.raises(UnknownOutcome):
        m._helper_exchange(
            (sys.executable, "-I", "-B", "-c", "raise SystemExit(99)"),
            b"x" * (m._REQUEST_LIMIT + 1),
        )


def test_probe_transport_loss_is_unknown_never_ready(wiring, monkeypatch):
    w = wiring
    save_ready(w)
    stub_resume(w, monkeypatch)
    work = w.backend.verify_ready(w.lane, lambda: None)
    monkeypatch.setattr(m, "_helper_exchange", Mock(side_effect=OSError(CANARY)))
    assert work.recording_probe() is m.Readiness.UNKNOWN


def test_legacy_all_in_one_execstart_cannot_be_adopted(wiring, monkeypatch):
    w = wiring
    host = m.StorageServices()
    label = "Ear mapped C32 " + w.lane.plan.claim + " storage.service"
    state = "\n".join(
        (
            "LoadState=loaded",
            "ActiveState=active",
            "Description=" + label,
            "Transient=yes",
            "DropInPaths=",
            "KillMode=process",
            "TimeoutStopUSec=infinity",
            "SendSIGKILL=no",
            "NoNewPrivileges=yes",
            "Restart=on-failure",
            "RestartUSec=1min 5s",
            "StartLimitIntervalUSec=1min",
            "StartLimitBurst=3",
        )
    )
    legacy = [sys.executable, "-E", "-s", "-B", "/legacy/provision_lane.py", str(w.lane.root)]
    replies = iter(
        (
            state,
            json.dumps({"data": ["/org/freedesktop/systemd1/unit/synthetic"]}),
            json.dumps({"data": [[sys.executable, legacy, False]]}),
        )
    )
    command = Mock(side_effect=lambda argv: SimpleNamespace(returncode=0, stdout=next(replies)))
    monkeypatch.setattr(m.local, "_command", command)
    with pytest.raises(UnknownOutcome, match="entrypoint mismatch"):
        host(w.lane)
    assert command.call_count == 3
    assert all("start" not in call.args[0] for call in command.call_args_list)


@pytest.mark.parametrize("returned", [False, True, "verified"])
def test_attest_is_raising_none_contract_not_a_truthy_verdict(wiring, returned):
    w = wiring
    w.attest.return_value = returned
    with pytest.raises(UnknownOutcome):
        w.backend.check_launches(w.inventory, w.directory, w.layout)


def verify_gateway_http(r):
    with r.w.backend._gateway_verification(r.w.lane, lambda: None):
        r.w.backend._verify_http(r.w.lane, r.w.entries, lambda: None)


@pytest.fixture
def live_gateway(wiring, tmp_path, monkeypatch):
    """Synthetic procfs only: no namespace, mapped UID, systemd or service startup."""
    w = wiring
    assembly = save_ready(w)
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr(m, "_PROC", proc)
    monkeypatch.setattr(m, "_LIVE_TIMEOUT", 0)

    def process(pid, ppid, ticks, *, uid=1000, nspid=None):
        root = proc / str(pid)
        root.mkdir(exist_ok=True)
        fields = ["S", str(ppid), *(["0"] * 17), str(ticks), "0"]
        (root / "stat").write_text(f"{pid} (synthetic ) comm) " + " ".join(fields))
        status = {
            "Pid": str(pid),
            "PPid": str(ppid),
            "NSpid": " ".join(map(str, nspid or [pid])),
            "Uid": " ".join([str(uid)] * 4),
            "Gid": " ".join([str(uid)] * 4),
            "NoNewPrivs": "1",
            "Groups": "",
            **dict.fromkeys(("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh"), "0"),
        }
        (root / "status").write_text("\n".join(f"{key}:\t{value}" for key, value in status.items()))
        for name in ("uid_map", "gid_map"):
            (root / name).write_text("0 1000 1\n1 100000 65536\n")

    process(301, 1, 10)
    process(302, 301, 20)
    process(303, 302, 30)
    process(304, 303, 40, uid=110000, nspid=[304, 1])
    process(305, 304, 50, uid=110000, nspid=[305, 2])
    # An old/unrelated listener may have identical namespace-local PID/UID.
    process(306, 999, 50, uid=110000, nspid=[306, 2])
    proof = {"version": 1, "subject": "alice", "pid": 2, "journal_device": 7, "journal_inode": 900}
    live = {
        "version": 1,
        "marker": m._marker(w.lane, assembly),
        "nonce": "c" * 64,
        "wrapper": {"pid": 301, "startticks": 10},
        "launcher": {"pid": 302, "startticks": 20},
        "gateway": {"pid": 305, "startticks": 50},
        "proof": proof,
    }
    m._replace_live(w.lane.root, live)
    unit = {
        "LoadState": "loaded",
        "ActiveState": "active",
        "MainPID": "301",
        "KillMode": "process",
        "TimeoutStopUSec": "infinity",
        "SendSIGKILL": "no",
    }
    command = Mock(
        side_effect=lambda argv: SimpleNamespace(
            returncode=0, stdout="\n".join(f"{key}={value}" for key, value in unit.items())
        )
    )
    monkeypatch.setattr(m.local, "_command", command)
    verify_unit = Mock()
    monkeypatch.setattr(m.GatewayServices, "_verify_unit", verify_unit)
    requests = []

    def exchange(argv, raw):
        request = m.WorkerRequest.model_validate_json(raw)
        assert request.op == "verify"
        requests.append(request)
        if request.gateway_proof is not None and request.gateway_proof.model_dump() != proof:
            return {"status": "unknown"}
        return response(w)

    monkeypatch.setattr(m, "_helper_exchange", exchange)
    http = Mock()
    http.__enter__ = Mock(return_value=http)
    http.__exit__ = Mock(return_value=None)

    def get(url, **kwargs):
        document = (
            {"codec": 1, "scope": "recording_publish"}
            if "recording-publish" in url
            else {"codec": 1, "module": "api"}
        )
        return SimpleNamespace(status_code=200, json=lambda: document)

    http.get.side_effect = get  # Even the unrelated old listener always returns stats 200.
    monkeypatch.setattr(m.local.httpx, "Client", lambda **kw: http)
    monkeypatch.setattr(m.local.LocalLaneBackend, "_verify_http", staticmethod(STOCK_HTTP))
    return SimpleNamespace(
        w=w,
        proc=proc,
        process=process,
        live=live,
        proof=proof,
        unit=unit,
        command=command,
        verify_unit=verify_unit,
        requests=requests,
        http=http,
    )


def test_private_proof_resolves_unique_actual_descendant_and_preserves_publication(live_gateway):
    r = live_gateway
    assert (
        m._find_gateway(
            r.live["wrapper"], r.live["launcher"], m.GatewayProof.model_validate(r.proof)
        )
        == r.live["gateway"]
    )
    verify_gateway_http(r)
    assert r.http.get.call_count == 4
    assert r.requests[0].gateway_proof.model_dump() == r.proof
    r.verify_unit.assert_called()
    # Keep the concurrently-added optional publication contract, together with proof.
    r.w.backend._worker(
        r.w.lane,
        "verify",
        publication={"synthetic": True},
        gateway_proof=m.GatewayProof.model_validate(r.proof),
    )
    assert r.requests[-1].publication == {"synthetic": True}
    assert r.requests[-1].gateway_proof.model_dump() == r.proof
    assert all(
        "start" not in call.args[0] and "kill" not in call.args[0]
        for call in r.command.call_args_list
    )


@pytest.mark.parametrize(
    "damage",
    [
        "absent",
        "historical-only",
        "invalidated",
        "mainpid",
        "wrapper-ticks",
        "launcher-ticks",
        "gateway-ticks",
        "wrong-gateway",
        "parent",
        "nspid",
        "uid",
        "gid-map",
        "journal-inode",
        "subject",
        "marker",
        "stopping",
        "zombie",
    ],
)
def test_old_listener_200_never_overrides_missing_or_changed_live_proof(live_gateway, damage):
    r = live_gateway
    live = json.loads(json.dumps(r.live))
    if damage in {"absent", "historical-only"}:
        (r.w.lane.root / m._LIVE).unlink()
    elif damage == "invalidated":
        live["proof"] = None
    elif damage == "mainpid":
        r.unit["MainPID"] = "999"
    elif damage.endswith("ticks"):
        live[damage.split("-")[0]]["startticks"] += 1
    elif damage == "wrong-gateway":
        live["gateway"]["pid"] = 306
    elif damage == "parent":
        r.process(305, 306, 50, uid=110000, nspid=[305, 2])
    elif damage == "nspid":
        r.process(305, 304, 50, uid=110000, nspid=[305, 3])
    elif damage == "uid":
        r.process(305, 304, 50, uid=1000, nspid=[305, 2])
    elif damage == "gid-map":
        (r.proc / "305/gid_map").write_text("0 1000 65536\n")
    elif damage == "journal-inode":
        live["proof"]["journal_inode"] += 1
    elif damage == "subject":
        live["proof"]["subject"] = "bob"
    elif damage == "marker":
        live["marker"]["assembly_sha256"] = "0" * 64
    elif damage == "stopping":
        r.unit["ActiveState"] = "deactivating"
    elif damage == "zombie":
        path = r.proc / "305/stat"
        path.write_text(path.read_text().replace(") S ", ") Z "))
    if damage not in {"absent", "historical-only"}:
        m._replace_live(r.w.lane.root, live)
    with pytest.raises((UnknownOutcome, ValueError)):
        verify_gateway_http(r)
    assert r.http.get.call_count == 0  # The old stats 200 cannot even reach admission.
    assert (r.w.lane.root / m._READY).exists()  # Historical marker deliberately retained.


@pytest.mark.parametrize("mutation", ["after-http", "during-helper"])
def test_live_identity_rechecked_after_http_and_helper(live_gateway, monkeypatch, mutation):
    r = live_gateway

    def change():
        r.process(305, 304, 51, uid=110000, nspid=[305, 2])

    if mutation == "after-http":
        old = r.http.get.side_effect
        r.http.get.side_effect = lambda *a, **kw: (change(), old(*a, **kw))[1]
    else:
        old = m._helper_exchange
        monkeypatch.setattr(m, "_helper_exchange", lambda *a: (change(), old(*a))[1])
    with pytest.raises(UnknownOutcome):
        verify_gateway_http(r)


def test_proc_scan_only_stat_status_and_maps_for_proven_worker(live_gateway, monkeypatch):
    r = live_gateway
    read = m._proc_text
    paths = []

    def tracked(pid, name):
        paths.append((pid, name))
        assert name in {"status", "stat", "uid_map", "gid_map"}
        if name.endswith("_map"):
            assert pid == 305
        return read(pid, name)

    monkeypatch.setattr(m, "_proc_text", tracked)
    assert (
        m._find_gateway(
            r.live["wrapper"], r.live["launcher"], m.GatewayProof.model_validate(r.proof)
        )
        == r.live["gateway"]
    )
    assert {name for _, name in paths} == {"status", "stat", "uid_map", "gid_map"}


@pytest.mark.parametrize("change", ["nonce", "pid", "startticks"])
def test_live_cleanup_cannot_remove_another_instance(live_gateway, change):
    r = live_gateway
    replacement = json.loads(json.dumps(r.live))
    if change == "nonce":
        replacement["nonce"] = "d" * 64
    else:
        replacement["wrapper"][change] += 1
    m._replace_live(r.w.lane.root, replacement)
    m._clear_live(r.w.lane.root, r.live)
    assert m._read_live(r.w.lane.root) == replacement
    m._clear_live(r.w.lane.root, replacement)
    assert m._read_live(r.w.lane.root) is None


@pytest.mark.parametrize(
    "data",
    [
        b"x" * (m._FRAME_LIMIT + 1) + b"\n",
        b"",
        b"{}\n",
        b'{"version":1,"version":1}\n',
        b"\xff\n",
        b"SYNTHETIC_PRIVATE_ERROR\n",
    ],
)
def test_wrapper_bad_ready_frames_fail_closed_bounded_but_drain_join(
    wiring, monkeypatch, data, capsys
):
    w = wiring
    save_ready(w)
    old = {"nonce": "c" * 64, "wrapper": {"pid": 12345, "startticks": 10}, "proof": {"old": True}}
    m._replace_live(w.lane.root, old)
    children = []

    def popen(*args, **kw):
        live = m._read_live(w.lane.root)
        assert live is not None and live["proof"] is None
        script = f"import os; os.write(1, {data + CANARY.encode() * 1000!r}); os.read(0, 6)"
        child = REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kw)
        child.kill = child.terminate = child.send_signal = forbidden
        children.append(child)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    assert m.gateway_wrapper(w.lane.root) == 1
    assert children[0].returncode == 0
    assert m._read_live(w.lane.root) is None
    assert capsys.readouterr() == ("", "")


def test_public_entrypoints_use_proof_gate_not_legacy_http_marker(live_gateway, monkeypatch):
    r = live_gateway
    stub_resume(r.w, monkeypatch)  # Retain real bound/layout/config/ready control flow.
    # Restore the concrete gate instead of the legacy test fixture's proof stub.
    monkeypatch.setattr(
        r.w.backend,
        "_gateway_verification",
        m.OctopusMappedBackend._gateway_verification.__get__(r.w.backend),
    )
    monkeypatch.setattr(r.w.backend, "services", lambda lane: None)
    monkeypatch.setattr(r.w.backend, "gateway_services", lambda lane: None)
    (r.w.lane.root / m._LIVE).unlink()
    for method in ("resume", "verify_ready"):
        with pytest.raises(UnknownOutcome):
            getattr(r.w.backend, method)(r.w.lane, lambda: None)


def test_initial_provision_cannot_publish_ready_from_old_stats_200(wiring, monkeypatch):
    w = wiring
    backend = w.backend
    monkeypatch.setattr(m, "_LIVE_TIMEOUT", 0)
    monkeypatch.setattr(backend, "_socket_spec", lambda *a, **kw: None)
    monkeypatch.setattr(m.local, "_broker_target", lambda *a: object())
    monkeypatch.setattr(m.local, "_broker", lambda *a, **kw: None)
    monkeypatch.setattr(m.local, "_database", lambda *a: "synthetic-dsn")
    monkeypatch.setattr(m.local, "_identities", lambda *a: w.entries)
    monkeypatch.setattr(m.local, "_notes_rule", lambda *a: RULE)
    monkeypatch.setattr(m, "_helper_exchange", lambda *a: response(w, "prepare"))
    monkeypatch.setattr(backend, "services", lambda *a: None)

    def gateway(lane):
        marker = m._marker(lane, m.launcher.load_assembly(lane.root / m._ASSEMBLY))
        m.write_document(lane.root / m._STARTED, marker)
        # Simulates a new launch/bind failure with the OLD HTTP listener still up.

    monkeypatch.setattr(backend, "gateway_services", gateway)
    old_listener_200 = Mock(return_value=None)
    monkeypatch.setattr(m.local.LocalLaneBackend, "_verify_http", staticmethod(old_listener_200))
    with pytest.raises(UnknownOutcome):
        backend(w.lane, lambda: None)
    old_listener_200.assert_not_called()
    assert not (w.lane.root / m._READY).exists()
    assert (w.lane.root / m._STARTED).exists()


def test_ready_publication_and_later_probe_are_both_bound_to_live_gateway(
    live_gateway, monkeypatch
):
    r = live_gateway
    exchange = m._helper_exchange
    stub_resume(r.w, monkeypatch)
    monkeypatch.setattr(m, "_helper_exchange", exchange)
    monkeypatch.setattr(
        r.w.backend,
        "_gateway_verification",
        m.OctopusMappedBackend._gateway_verification.__get__(r.w.backend),
    )
    work = r.w.backend.verify_ready(r.w.lane, lambda: None)
    publications = [q for q in r.requests if q.publication is not None]
    from provision_accounts import _dto

    assert len(publications) == 1
    assert publications[0].publication == _dto(
        replace(r.w.lane, root=Path("/ear-c32/resources/alice")),
        r.w.inventory,
        m.VerifiedLane(r.w.entries["api_user"]["token"]),
    )
    (r.w.lane.root / m._LIVE).unlink()
    before = len(r.requests)
    assert work.recording_probe() is m.Readiness.UNKNOWN
    assert len(r.requests) == before  # No probe/worker launch once the live owner disappears.


def test_proc_startticks_not_cpu_counters_and_reuse_during_read_is_rejected(
    live_gateway, monkeypatch
):
    read = m._proc_text
    calls = []
    reused = [False]

    def racing(pid, name):
        text = read(pid, name)
        if name == "stat":
            calls.append(name)
            if len(calls) % 2 == 0:
                # The ignored final stat field may change as a live process runs.
                head, sep, _tail = text.rpartition(" ")
                text = head + sep + "123"
                if reused[0]:
                    text = text.replace(" 50 123", " 51 123")
        return text

    monkeypatch.setattr(m, "_proc_text", racing)
    assert m._process(305)["startticks"] == 50
    reused[0] = True
    with pytest.raises(UnknownOutcome):
        m._process(305)


def test_real_oversized_wrapper_pipe_drains_and_joins_without_kill(wiring, monkeypatch, capsys):
    w = wiring
    save_ready(w)
    children = []
    script = (
        "import sys,time; sys.stdout.buffer.write(b'x'*65536+b'\\n'); "
        "sys.stdout.flush(); time.sleep(.03); sys.stdout.buffer.write(b'trailing'); "
        "sys.stdout.flush()"
    )

    def popen(*args, **kwargs):
        child = REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kwargs)
        child.kill = forbidden
        child.terminate = forbidden
        child.send_signal = forbidden
        children.append(child)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    assert m.gateway_wrapper(w.lane.root) == 1
    assert len(children) == 1 and children[0].returncode == 0
    assert m._read_live(w.lane.root) is None
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("signum", m._SIGNALS)
def test_helper_stop_reaches_supervisor_and_drains_before_next_admission(
    tmp_path, monkeypatch, signum
):
    stop = threading.Event()
    drained = tmp_path / "drained"
    children = []
    previous = {sig: signal.getsignal(sig) for sig in m._SIGNALS}
    script = (
        "import sys,time; from pathlib import Path; sys.stdin.buffer.read(); "
        f"time.sleep(.02); Path({str(drained)!r}).write_text('drained')"
    )

    def popen(*args, **kwargs):
        child = REAL_POPEN(*args, **kwargs)
        child.kill = child.terminate = child.send_signal = forbidden
        children.append(child)
        handler = signal.getsignal(signum)
        assert callable(handler)
        handler(signum, None)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    # The real supervisor context owns TERM/INT; the concrete wrapper also owns HUP.
    with m.mapped_extraction.mvp_worker.stopping(stop):
        hup = signal.signal(signal.SIGHUP, lambda *_: stop.set())
        try:
            outer = {sig: signal.getsignal(sig) for sig in m._SIGNALS}
            with pytest.raises(UnknownOutcome):
                m._helper_exchange((sys.executable, "-I", "-B", "-c", script), b"{}\n")
            assert drained.read_text() == "drained"
            assert children[0].returncode == 0
            assert stop.is_set()
            assert {sig: signal.getsignal(sig) for sig in m._SIGNALS} == outer
            permit = Mock(return_value=True)
            monkeypatch.setattr(m.subprocess, "Popen", forbidden)
            assert m.mapped_extraction.call_lane((sys.executable,), stop, permit) is False
            permit.assert_not_called()
        finally:
            signal.signal(signal.SIGHUP, hup)
    assert {sig: signal.getsignal(sig) for sig in m._SIGNALS} == previous


@pytest.mark.parametrize("handler", [signal.SIG_DFL, signal.SIG_IGN])
def test_nested_draining_signals_do_not_invoke_default_or_ignored_handlers(monkeypatch, handler):
    handlers = dict.fromkeys(m._SIGNALS, handler)

    def install(signum, replacement):
        old = handlers[signum]
        handlers[signum] = replacement
        return old

    monkeypatch.setattr(
        m,
        "signal",
        SimpleNamespace(**(vars(signal) | {"signal": install, "getsignal": handlers.__getitem__})),
    )
    with m._draining_signals() as outer, m._draining_signals() as inner:
        installed = handlers[signal.SIGTERM]
        assert callable(installed)
        installed(signal.SIGTERM, None)
        assert outer[0] and inner[0]
    assert handlers == dict.fromkeys(m._SIGNALS, handler)


@pytest.mark.parametrize(
    "damage",
    [
        "none",
        "external-veto",
        "absent",
        "proof-missing",
        "mainpid",
        "wrapper-ticks",
        "launcher-ticks",
        "gateway-ticks",
        "gateway-gone",
        "journal-missing",
        "journal-changed",
        "journal-proof-changed",
        "nonce-changed",
        "restarted",
        "during-helper",
        "stop-during-helper",
    ],
)
def test_extraction_reverifies_each_permit_without_cancelling_admitted_work(
    live_gateway, monkeypatch, damage
):
    r = live_gateway
    exchange = m._helper_exchange
    stub_resume(r.w, monkeypatch)
    monkeypatch.setattr(m, "_helper_exchange", exchange)
    monkeypatch.setattr(
        r.w.backend,
        "_gateway_verification",
        m.OctopusMappedBackend._gateway_verification.__get__(r.w.backend),
    )
    work = r.w.backend.verify_ready(r.w.lane, lambda: None)
    r.requests.clear()
    stop = threading.Event()
    admitted = []
    completed = []

    def external():
        # The proof helper must complete again BEFORE the external lifecycle grant.
        assert len(r.requests) == len(admitted) + 1
        admitted.append("external")
        return not (damage == "external-veto" and len(admitted) == 2)

    permit = Mock(side_effect=external)

    def call_lane(fixed, received_stop, guarded):
        assert received_stop is stop
        assert fixed == m.launcher.build_argv(
            r.w.lane.root / m._ASSEMBLY, "service_verify", "alice", ("extraction",)
        )
        assert guarded() is True
        live = json.loads(json.dumps(r.live))
        if damage == "absent":
            (r.w.lane.root / m._LIVE).unlink()
        elif damage == "proof-missing":
            live["proof"] = None
        elif damage == "mainpid":
            r.unit["MainPID"] = "999"
        elif damage.endswith("ticks"):
            live[damage.split("-")[0]]["startticks"] += 1
        elif damage == "gateway-gone":
            (r.proc / "305/stat").unlink()
        elif damage in {"journal-missing", "journal-changed"}:
            # The mapped helper alone can check the actual journal/receipt.
            monkeypatch.setattr(m, "_helper_exchange", lambda *a: {"status": "unknown"})
        elif damage == "journal-proof-changed":
            live["proof"]["journal_inode"] += 1
        elif damage == "nonce-changed":
            live["nonce"] = "d" * 64
        elif damage == "restarted":
            r.process(305, 304, 51, uid=110000, nspid=[305, 2])
            live["gateway"]["startticks"] = 51
        elif damage in {"during-helper", "stop-during-helper"}:

            def change(*args):
                if damage == "during-helper":
                    r.process(305, 304, 51, uid=110000, nspid=[305, 2])
                else:
                    stop.set()
                return exchange(*args)

            monkeypatch.setattr(m, "_helper_exchange", change)
        if damage not in {"none", "external-veto", "absent"}:
            m._replace_live(r.w.lane.root, live)
        # Already admitted work completes even if proof disappears in flight.
        completed.append("first-phase")
        assert guarded() is (damage == "none")
        return True

    bridge = Mock(side_effect=call_lane)
    monkeypatch.setattr(m.mapped_extraction, "call_lane", bridge)
    assert work.extraction_tick(stop, permit) is True
    bridge.assert_called_once()
    assert completed == ["first-phase"]
    assert permit.call_count == (2 if damage in {"none", "external-veto"} else 1)
    assert all(q.gateway_proof is not None for q in r.requests)


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
def test_raising_original_handler_is_deferred_until_helper_is_joined(tmp_path, monkeypatch, error):
    drained = tmp_path / "drained"
    children = []
    script = (
        "import sys; from pathlib import Path; sys.stdin.buffer.read(); "
        f"Path({str(drained)!r}).write_text('done')"
    )

    def stop(*args):
        raise error()

    previous = signal.signal(signal.SIGTERM, stop)

    def popen(*args, **kwargs):
        child = REAL_POPEN(*args, **kwargs)
        child.kill = child.terminate = child.send_signal = forbidden
        children.append(child)
        # Simulate delivery before Popen returns ownership to the helper.
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    try:
        with pytest.raises(error):
            m._helper_exchange((sys.executable, "-I", "-B", "-c", script), b"{}\n")
        assert signal.getsignal(signal.SIGTERM) is stop
        assert drained.read_text() == "done" and children[0].returncode == 0
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_extraction_real_pipe_finishes_inflight_then_vetoes_next_phase(live_gateway, monkeypatch):
    r = live_gateway
    exchange = m._helper_exchange
    stub_resume(r.w, monkeypatch)
    monkeypatch.setattr(m, "_helper_exchange", exchange)
    monkeypatch.setattr(
        r.w.backend,
        "_gateway_verification",
        m.OctopusMappedBackend._gateway_verification.__get__(r.w.backend),
    )
    work = r.w.backend.verify_ready(r.w.lane, lambda: None)
    completed = r.w.lane.root / "synthetic-completed"
    live_path = r.w.lane.root / m._LIVE
    # Real pipe handshake: drop proof DURING admitted work, finish that work,
    # then request a second phase and require EOF rather than another grant.
    script = rf"""
import sys
from pathlib import Path
print('{{"status":"at_gate"}}', flush=True)
assert sys.stdin.buffer.readline() == b'continue\n'
Path({str(live_path)!r}).unlink()
Path({str(completed)!r}).write_text('first phase completed')
print('{{"status":"at_gate"}}', flush=True)
assert sys.stdin.buffer.readline() == b''
print('{{"status":"not_admitted"}}', flush=True)
raise SystemExit(3)
"""
    children = []

    def popen(argv, **kwargs):
        child = REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kwargs)
        child.kill = child.terminate = child.send_signal = forbidden
        children.append(child)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    permit = Mock(return_value=True)
    assert work.extraction_tick(threading.Event(), permit) is False
    permit.assert_called_once()
    assert completed.read_text() == "first phase completed"
    assert len(children) == 1 and children[0].returncode == 3


# Real child, stock Gateway + HTTP + SQLite; only mapped mount/UID checks,
# provider and Storage transport are synthetic. ALL outbound connects forbidden.
_GATEWAY_PROCESS = r"""
import asyncio, os, socket, sys, time
from contextlib import contextmanager
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import octopus_mapped_services as service
import ear_llm_gateway.account_profile as profile_module
import ear_storage_client.remote as remote_module
from ear_llm_gateway.models import ProviderResult
from ear_storage_client import MemoryStorage
root = Path(sys.argv[2])

def forbidden(*args, **kwargs):
    raise AssertionError("outbound connect forbidden in synthetic Gateway")
socket.socket.connect = socket.socket.connect_ex = forbidden
store = MemoryStorage()

def event(name):
    with (root / "events").open("a") as handle:
        handle.write(name + "\n")

@contextmanager
def roots():
    with service._directory(root / "writer") as fd:
        yield root / "profile.json", root / "journal", fd
service._mapped_roots = roots
original_journal = service.open_journal
@contextmanager
def journal(*args, **kwargs):
    try:
        with original_journal(*args, **kwargs) as value:
            yield value
    finally:
        event("journal_closed")
service.open_journal = journal

@contextmanager
def remote(token, url, *, module="extraction", **kwargs):
    client = store.client(module)
    if module == "llm_gateway":
        original_write = client.write
        def write(*args, **kwargs):
            value = original_write(*args, **kwargs)
            event("audit_written")
            return value
        client.write = write
    try:
        yield client
    finally:
        if module == "llm_gateway":
            event("writer_closed")
remote_module.RemoteStorageClient = remote

class Provider:
    def __init__(self, **kwargs):
        pass
    def complete(self, call, **kwargs):
        event("provider_entered")
        (root / "entered").touch()
        # Test-fixture release only: never a process kill or production deadline.
        deadline = time.monotonic() + 15
        while not (root / "release").exists():
            assert time.monotonic() < deadline, "test did not release synthetic provider"
            time.sleep(.005)
        event("provider_finished")
        return ProviderResult({"synthetic": True})
profile_module.AccountProfileProvider = Provider

original_control = service._gateway_control
@contextmanager
def control(stop):
    async def observed():
        await stop.wait()
        event("stop_observed")
    task = asyncio.create_task(observed())
    try:
        with original_control(stop) as valid:
            yield valid
    finally:
        if not task.done():
            task.cancel()  # Test event observer only, never request/worker work.
service._gateway_control = control
# Inject failure on the REAL asyncio listener used by REAL Uvicorn.shutdown.
# The "before" case leaves the listener alive, exercising the admission fence.
if (root / "close-fault").exists():
    original_server = service._server
    def server(*args, **kwargs):
        value = original_server(*args, **kwargs)
        shutdown = value.shutdown
        wait_tasks = value._wait_tasks_to_complete
        async def observed_wait():
            event("uvicorn_wait_tasks")
            await wait_tasks()
        async def observed_shutdown(*args, **kwargs):
            try:
                await shutdown(*args, **kwargs)
            except OSError:
                assert any(not task.done() for task in value.server_state.tasks)
                event("shutdown_failed_with_tasks")
                raise
        value.shutdown = observed_shutdown
        value._wait_tasks_to_complete = observed_wait
        return value
    service._server = server
    original_ready = service._gateway_ready
    # asyncio.Server.close itself, not a pre-drained fake Server. Persistent
    # errors cover both the owner's close and Uvicorn's subsequent close.
    close = asyncio.Server.close
    def fail_close(self):
        if (root / "close-fault").read_text() == "after":
            close(self)
        raise OSError("synthetic listener close failure")
    def ready(*args):
        asyncio.Server.close = fail_close
        original_ready(*args)
    service._gateway_ready = ready
args = ["gateway", "alice"] + (["--initialize"] if sys.argv[3] == "first" else [])
raise SystemExit(service.main(args))
"""


# Exercise the production fork/exec/reap/stdio handoff without mounting a rootfs
# or claiming a real PID namespace. ONLY the PID-1 precondition and fixed test
# exec target are replaced. The worker is another actual Python process.
_GATEWAY_REAPER = r"""
import os, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import octopus_mapped_launcher as launcher
launcher.os = SimpleNamespace(**vars(os))
launcher.os.getpid = lambda: 1

def execute(spec, config):
    os.execve(sys.executable, (sys.executable, "-B", "-c", sys.argv[4], *sys.argv[1:4]), {})
launcher._exec = execute
raise SystemExit(launcher._run_pid1(None, None))
"""


def _eventually(predicate):
    from time import monotonic, sleep

    deadline = monotonic() + 8
    while not predicate():
        assert monotonic() < deadline, "synthetic Gateway progress not observed"
        sleep(0.005)


@pytest.fixture
def gateway_process(tmp_path):
    import socket

    root = tmp_path / "synthetic-gateway"
    root.mkdir(mode=0o700)
    for name in ("writer", "journal"):
        (root / name).mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    document = {
        "version": 1,
        "subject": "alice",
        "storage_url": "http://127.0.0.1:18001" if port != 18001 else "http://127.0.0.1:18003",
        "gateway_port": port,
        "storage_token": "s" * 43,
        "approved_base_urls": ["https://synthetic.invalid/v1"],
    }
    config = root / "writer" / "writer.json"
    config.write_text(json.dumps(document))
    config.chmod(0o600)
    children = []

    def start(first=True, **kwargs):
        child = REAL_POPEN(
            (
                sys.executable,
                "-B",
                "-c",
                _GATEWAY_REAPER,
                str(HERE),
                str(root),
                "first" if first else "normal",
                _GATEWAY_PROCESS,
            ),
            **kwargs,
        )
        child.kill = child.terminate = child.send_signal = forbidden
        children.append(child)
        return child

    try:
        yield SimpleNamespace(root=root, port=port, start=start, children=children)
    finally:
        (root / "release").touch()
        for child in children:
            if child.stdin is not None:
                child.stdin.close()  # Failure cleanup uses the same EOF drain, never kill.
            child.wait(timeout=20)  # Test assertion deadline only; Popen.wait never kills.
            for handle in (child.stdout, child.stderr):
                if handle is not None:
                    handle.close()


def _synthetic_request(port, call_id):
    import http.client

    body = json.dumps(
        {
            "call_id": call_id,
            "module": "extraction",
            "purpose": "synthetic",
            "model": "default",
            "root_feedback_id": "system",
            "depth": 0,
            "data": {"text": "synthetic"},
        }
    )
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(
            "POST",
            "/v1/complete",
            body,
            {
                "Authorization": "Bearer " + "a" * 43,
                "Content-Type": "application/json",
            },
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _read_frame(child):
    import selectors

    with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        assert selector.select(8), "missing private Gateway frame"
        return child.stdout.readline(513)


def _listener_closed(port):
    import socket

    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize("inflight", [False, True])
def test_real_wrapper_gateway_graceful_stop_and_same_journal_restart(
    wiring, gateway_process, monkeypatch, inflight
):
    import http.client
    from concurrent.futures import ThreadPoolExecutor

    w, child_fixture = wiring, gateway_process
    config = save_assembly(w)
    m.write_document(w.lane.root / m._INTENT, m._marker(w.lane, config))
    # Namespace/UID ancestry remains a separately tested production check. Here
    # only its local identity proof is substituted; HTTP/protocol/waits are real.
    monkeypatch.setattr(m, "_find_gateway", lambda host, launched, proof: launched)
    children = []
    grants = []

    def popen(argv, **kwargs):
        first = argv[-1] == "--initialize"
        grants.append(first)
        child = child_fixture.start(first, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    root = child_fixture.root
    call_id = new_id()

    def drive(with_request):
        try:
            _eventually(lambda: (m._read_live(w.lane.root) or {}).get("proof"))
            if with_request:
                idle = http.client.HTTPConnection("127.0.0.1", child_fixture.port, timeout=2)
                idle.request("GET", "/health/live")
                assert idle.getresponse().read() == b'{"status":"alive"}'
                with ThreadPoolExecutor(1) as request_pool:
                    response = request_pool.submit(_synthetic_request, child_fixture.port, call_id)
                    _eventually(lambda: (root / "entered").exists())
                    os.kill(os.getpid(), signal.SIGTERM)  # HOST wrapper only, never a group.
                    _eventually(lambda: _listener_closed(child_fixture.port))
                    assert children[-1].poll() is None
                    # Observe the server's FIN before closing the keep-alive.
                    # Sending into an already closed connection may elicit RST
                    # and erase TIME_WAIT, accidentally hiding the restart bug.
                    try:
                        assert idle.sock is not None
                        assert idle.sock.recv(1) == b""  # Closed: no further admission.
                    finally:
                        idle.close()
                    assert m._read_live(w.lane.root) is None
                    events = (root / "events").read_text().splitlines()
                    assert "writer_closed" not in events and "journal_closed" not in events
                    with (
                        pytest.raises((ValueError, BlockingIOError)),
                        services.open_journal(root / "journal", "alice"),
                    ):
                        pytest.fail("second writer admitted during drain")
                    (root / "release").touch()
                    status, body = response.result(8)
                    assert status == 200 and body["record_saved"] is True
            else:
                os.kill(os.getpid(), signal.SIGTERM)
        except BaseException:
            (root / "release").touch()
            for child in children:
                if child.poll() is None and child.stdin is not None and not child.stdin.closed:
                    # On test failure request graceful stop rather than strand it.
                    with suppress(OSError, ValueError):
                        child.stdin.write(m.launcher.GATEWAY_STOP)
            raise

    with ThreadPoolExecutor(1) as pool:
        driver = pool.submit(drive, inflight)
        assert m.gateway_wrapper(w.lane.root) == 0
        driver.result(10)
    events = (root / "events").read_text().splitlines()
    assert events.index("writer_closed") < events.index("journal_closed")
    if inflight:
        assert events.index("stop_observed") < events.index("provider_finished")
        assert (
            events.index("provider_finished")
            < events.index("audit_written")
            < events.index("writer_closed")
        )
    assert _listener_closed(child_fixture.port)
    inode = (root / "journal" / "journal.sqlite3").stat().st_ino
    with services.open_journal(root / "journal", "alice") as journal:
        if inflight:
            assert journal.get(call_id, "extraction")["phase"] == "saved"
        assert journal.pending_ids() == []
    # SAME port, writer config, DB and receipts. No SO_REUSEADDR: inherit the
    # old socket's real TIME_WAIT, fail closed, then use the unit retry delay.
    writer_path = root / "writer" / "writer.json"
    writer_before = writer_path.read_bytes()
    receipts = {
        name: (root / "journal" / name).read_bytes() for name in (services._LOCK, services._RECEIPT)
    }
    if inflight:
        import errno
        from time import sleep

        time_wait = [line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]]
        assert any(
            int(row[1].split(":")[1], 16) == child_fixture.port and row[3] == "06"
            for row in time_wait
        )
        with pytest.raises(OSError) as busy:
            services._listen(child_fixture.port)
        assert busy.value.errno == errno.EADDRINUSE
        before = (root / "events").read_bytes()
        assert m.gateway_wrapper(w.lane.root) == 1  # Real failed automatic-start attempt.
        assert m._read_live(w.lane.root) is None
        assert (root / "events").read_bytes() == before  # No journal/replay/writer opened.
        sleep(m._RESTART_SECONDS)  # Real wait, NOT a mocked clock or another port.
    with ThreadPoolExecutor(1) as pool:
        driver = pool.submit(drive, False)
        assert m.gateway_wrapper(w.lane.root) == 0
        driver.result(10)
    assert grants == ([True, False, False] if inflight else [True, False])
    assert [child.returncode for child in children] == ([0, 1, 0] if inflight else [0, 0])
    assert writer_path.read_bytes() == writer_before
    assert all((root / "journal" / name).read_bytes() == raw for name, raw in receipts.items())
    assert (root / "journal" / "journal.sqlite3").stat().st_ino == inode
    assert m._read_live(w.lane.root) is None


@pytest.mark.parametrize("control", [b"", b"sto", b"x" * 65536, b"stop\nkill 1\n"])
@pytest.mark.parametrize("inflight", [False, True])
def test_real_gateway_control_loss_or_bad_frame_drains_but_never_acknowledges(
    gateway_process, control, inflight
):
    from concurrent.futures import ThreadPoolExecutor

    f = gateway_process
    child = f.start(
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env={}
    )
    assert json.loads(_read_frame(child))["subject"] == "alice"
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(_synthetic_request, f.port, new_id()) if inflight else None
        try:
            if inflight:
                _eventually(lambda: (f.root / "entered").exists())
            # Parser may reject a large frame before all bytes are written.
            with suppress(BrokenPipeError):
                child.stdin.write(control)
            child.stdin.close()
            _eventually(lambda: _listener_closed(f.port))
            if inflight:
                assert child.poll() is None
                assert "writer_closed" not in (f.root / "events").read_text()
        finally:
            (f.root / "release").touch()
        if response is not None:
            assert response.result(8)[0] == 200
    assert child.wait(timeout=8) == 1
    assert child.stdout.read() == b""  # EOF/bad frame cannot masquerade as success.
    assert child.stderr.read() == b"mapped services unavailable\n"
    assert (f.root / "events").read_text().splitlines()[-2:] == ["writer_closed", "journal_closed"]


@pytest.mark.parametrize(
    "reply,exit_code",
    [
        (b"", 0),
        (b'{"status":"stopped"}\n', 7),
        (b'{"status":"stopped"}\nextra\n', 0),
        (b'{"status":"stopped"}\n' * 2, 0),
        (b'{"status":"stopped","pid":2}\n', 0),
    ],
)
def test_wrapper_requires_exact_ack_and_successful_join(wiring, monkeypatch, reply, exit_code):
    save_ready(wiring)
    children = []

    def popen(*args, **kwargs):
        script = f"import os; os.read(0,6); os.write(1, {reply!r}); raise SystemExit({exit_code})"
        child = REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kwargs)
        children.append(child)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        return child

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    assert m.gateway_wrapper(wiring.lane.root) == 1
    assert children[0].returncode == exit_code
    assert m._read_live(wiring.lane.root) is None


def test_real_gateway_fragmented_stop_ack_follows_resource_close(gateway_process):
    f = gateway_process
    child = f.start(
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env={}
    )
    assert json.loads(_read_frame(child))["subject"] == "alice"
    for chunk in (b"s", b"to", b"p", b"\n"):
        child.stdin.write(chunk)
    child.stdin.close()
    assert _read_frame(child) == m.launcher.GATEWAY_STOPPED
    assert (f.root / "events").read_text().splitlines()[-2:] == ["writer_closed", "journal_closed"]
    assert child.wait(timeout=8) == 0
    assert child.stdout.read() == child.stderr.read() == b""


def test_wrapper_ack_is_not_permission_to_detach_before_process_exit(wiring, monkeypatch, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from time import sleep

    save_ready(wiring)
    ack, release = tmp_path / "ack", tmp_path / "release"
    children, returned = [], threading.Event()

    def popen(*args, **kwargs):
        script = (
            "import os,time; from pathlib import Path; os.read(0,6); "
            f"os.write(1,{m.launcher.GATEWAY_STOPPED!r}); os.close(1); "
            f"Path({str(ack)!r}).touch()\n"
            f"while not Path({str(release)!r}).exists(): time.sleep(.005)\n"
        )
        child = REAL_POPEN((sys.executable, "-I", "-B", "-c", script), **kwargs)
        children.append(child)
        handler = signal.getsignal(signal.SIGTERM)
        assert callable(handler)
        handler(signal.SIGTERM, None)
        return child

    def observe():
        try:
            _eventually(ack.exists)
            sleep(0.05)
            assert not returned.is_set() and children[0].poll() is None
            with pytest.raises(BlockingIOError), m._gateway_lock(wiring.lane.root):
                pytest.fail("host lock released before launcher joined")
        finally:
            release.touch()

    monkeypatch.setattr(m.subprocess, "Popen", popen)
    with ThreadPoolExecutor(1) as pool:
        observation = pool.submit(observe)
        assert m.gateway_wrapper(wiring.lane.root) == 0
        returned.set()
        observation.result(5)
    assert children[0].returncode == 0 and release.exists()


@pytest.mark.parametrize("close_fault", ["before", "after"])
def test_real_uvicorn_close_failure_drains_pending_requests_without_success_ack(
    gateway_process, close_fault
):
    import http.client
    from concurrent.futures import ThreadPoolExecutor

    f = gateway_process
    (f.root / "close-fault").write_text(close_fault)
    child = f.start(
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, env={}
    )
    assert json.loads(_read_frame(child))["subject"] == "alice"
    call_id = new_id()
    idle = http.client.HTTPConnection("127.0.0.1", f.port, timeout=2)
    idle.request("GET", "/health/live")
    assert idle.getresponse().read() == b'{"status":"alive"}'
    with ThreadPoolExecutor(1) as pool:
        response = pool.submit(_synthetic_request, f.port, call_id)
        try:
            _eventually(lambda: (f.root / "entered").exists())
            child.stdin.write(m.launcher.GATEWAY_STOP)
            _eventually(lambda: "shutdown_failed_with_tasks" in (f.root / "events").read_text())
            events = (f.root / "events").read_text().splitlines()
            assert "uvicorn_wait_tasks" not in events  # Actual Uvicorn skipped its drain.
            assert "writer_closed" not in events and "journal_closed" not in events
            assert child.poll() is None and not response.done()
            with (
                pytest.raises((ValueError, BlockingIOError)),
                services.open_journal(f.root / "journal", "alice"),
            ):
                pytest.fail("writer lock released under pending request")
            try:
                idle.request("GET", "/health/live")
                denied = idle.getresponse()
                assert denied.status == 503
                denied.read()
            except (OSError, http.client.HTTPException):
                pass  # A closed keep-alive is also denied admission.
            if close_fault == "before":
                # Listener still accepts TCP: the admission fence itself must
                # reject even a brand-new request, without invoking the provider.
                denied_status, denied_body = _synthetic_request(f.port, new_id())
                assert denied_status == 503 and denied_body == {"code": "gateway_stopping"}
                assert (f.root / "events").read_text().count("provider_entered") == 1
        finally:
            idle.close()
            (f.root / "release").touch()
        status, body = response.result(8)
        assert status == 200 and body["record_saved"] is True
    assert child.wait(timeout=8) == 1
    assert child.stdout.read() == b""  # Valid stop command still cannot get success ack.
    assert child.stderr.read() == b"mapped services unavailable\n"
    events = (f.root / "events").read_text().splitlines()
    assert (
        events.index("shutdown_failed_with_tasks")
        < events.index("provider_finished")
        < events.index("audit_written")
        < events.index("writer_closed")
        < events.index("journal_closed")
    )
    with services.open_journal(f.root / "journal", "alice") as journal:
        assert journal.get(call_id, "extraction")["phase"] == "saved"
        assert journal.pending_ids() == []


@pytest.mark.parametrize("kind", ["storage", "gateway"])
@pytest.mark.parametrize("active", ["active", "inactive", "failed"])
def test_loaded_units_accept_safe_retry_policy(wiring, monkeypatch, kind, active):
    host = m.StorageServices() if kind == "storage" else m.GatewayServices()
    fields = {
        "LoadState": "loaded",
        "ActiveState": active,
        "Description": "Ear mapped C32 " + wiring.lane.plan.claim + f" {kind}.service",
        "Transient": "yes",
        "DropInPaths": "",
        "KillMode": "process",
        "TimeoutStopUSec": "infinity",
        "SendSIGKILL": "no",
        "NoNewPrivileges": "yes" if kind == "storage" else "no",
        "Restart": "on-failure",
        "RestartUSec": "1min 5s",
        "StartLimitIntervalUSec": "1min",
        "StartLimitBurst": "3",
    }
    command = Mock(
        return_value=SimpleNamespace(
            returncode=0, stdout="\n".join(f"{k}={v}" for k, v in fields.items())
        )
    )
    monkeypatch.setattr(m.local, "_command", command)
    verify = Mock()
    monkeypatch.setattr(host, "_verify_unit", verify)
    host(wiring.lane)
    verify.assert_called_once_with(host.unit(wiring.lane), wiring.lane)
    assert command.call_count == (1 if active == "active" else 2)
    if active != "active":
        assert command.call_args.args[0] == [
            "/usr/bin/systemctl",
            "--user",
            "start",
            host.unit(wiring.lane),
        ]
