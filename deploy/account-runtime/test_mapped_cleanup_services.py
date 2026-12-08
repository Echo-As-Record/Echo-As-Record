"""Single-lane purge fences; optional local throwaway user units, never a deployed API."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import mapped_cleanup_services as m
    from provision_accounts import Lane, Plan
    from provision_lane_socket import _peer_acl
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def isolated_dispatcher(monkeypatch):
    # pytest is not deployed as the dedicated mapped scheduler; its worker tree
    # is explicitly simulated even when testing two real local service units.
    monkeypatch.setattr(m, "_dispatch_quiet", lambda backend: None)


def test_only_scheduler_and_known_idle_descendants_may_remain():
    parent = {11: 10, 12: 11, 13: 12, 22: 1, 31: 10}
    m._known_group({10, 11, 12, 13}, 10, {11}, parent.__getitem__)
    for extra in (22, 31):  # orphan and unrecognized *current* direct child
        with pytest.raises(m.UnknownOutcome):
            m._known_group({10, 11, 12, 13, extra}, 10, {11}, parent.__getitem__)


def make_lane(tmp):
    root = tmp / "alpha"
    root.mkdir(mode=0o700)
    plan = Plan(
        subject="alpha",
        claim=uuid.uuid4().hex[:24],
        fingerprint="a" * 64,
        binding_token="b" * 43,
        pg_password="p" * 43,
        nats_token="n" * 43,
        storage_port=23001,
        gateway_port=23002,
        nats_port=23003,
    )
    return Lane(plan, root)


def resources(tmp):
    slot = tmp / "slot"
    slot.mkdir(mode=0o700)
    m.FairSlot(slot, ()).initialize()
    backend = SimpleNamespace(
        inventory=SimpleNamespace(managed_runtime_resources_directory=tmp),
        _bound=lambda lane, check: check(),
    )
    smoke = Mock(unknown=False)
    smoke.acquire.return_value = True
    return m.FreshServices(backend, slot, smoke)


def snapshot(lane, kind):
    return {
        "invocation": "a" * 32,
        "main": {"pid": os.getpid(), "startticks": 1},
        "group": "/example/" + m._KINDS[kind].unit(lane),
        "binding": "b" * 64 if kind == "gateway" else [1, 2],
    }


@pytest.mark.parametrize("fault", ["claim", "busy", "missing", "smoke_unknown", "smoke_busy"])
def test_guard_refuses_unknown_or_busy_work_without_reset(tmp_path, fault):
    services = resources(tmp_path)
    lock = services.slot / "slot.lock"
    path = services.slot / "slot.json"
    with lock.open("rb") as fd:
        if fault == "claim":
            path.write_text(
                json.dumps(
                    {"version": 1, "last": "alpha", "pending": {"lane": "alpha", "token": "a" * 32}}
                )
            )
        elif fault == "busy":
            fcntl.flock(fd, fcntl.LOCK_EX)
        elif fault == "missing":
            lock.unlink()
        elif fault == "smoke_unknown":
            services.smoke.unknown = True
        else:
            services.smoke.acquire.return_value = False
        before = path.read_bytes()
        with (
            pytest.raises((m.UnknownOutcome, OSError, ValueError, RuntimeError)),
            services._quiet(),
        ):
            pytest.fail("unknown work admitted")
        assert path.read_bytes() == before
        assert (fault == "missing") == (not lock.exists())
        services.smoke.release.assert_not_called()


def test_identity_and_receipts_required_after_restart(tmp_path, monkeypatch):
    services = resources(tmp_path)
    lane = make_lane(tmp_path)
    monkeypatch.setattr(m, "_unit_proof", lambda backend, lane, k: snapshot(lane, k))
    proof = services.capture(lane)
    assert all(
        secret not in json.dumps(proof) for secret in (lane.plan.pg_password, lane.plan.nats_token)
    )
    monkeypatch.setattr(services, "_socket_absent", lambda _: None)
    monkeypatch.setattr(m, "_gone", lambda _: True)
    monkeypatch.setattr(m, "_empty_group", lambda _: True)
    # Disappeared before observing clean exit is not success.
    with pytest.raises(m.UnknownOutcome):
        services.absent(lane, proof)
    for kind, p in proof["units"].items():
        m.write_document(
            lane.root / f"cleanup-{kind}-drained.json",
            {"version": 1, **m._target(lane), "service": kind, "proof": p},
        )
    assert services.absent(lane, proof)
    for changed in ({"subject": "beta"}, {"fingerprint": "b" * 64}, {"boot": "old-boot"}):
        with pytest.raises(m.UnknownOutcome):
            services.remove(lane, proof | changed, lambda: pytest.fail("guard admitted"))
    assert services.post_erase_absent(lane, proof)
    monkeypatch.setattr(m, "_empty_group", lambda _: False)
    with pytest.raises(m.UnknownOutcome):
        services.post_erase_absent(lane, proof)


def test_replaced_invocation_gets_no_signal(tmp_path, monkeypatch):
    lane = make_lane(tmp_path)
    p = snapshot(lane, "gateway")
    from contextlib import nullcontext

    monkeypatch.setattr(m, "_reference", lambda _: nullcontext())
    monkeypatch.setattr(
        m,
        "_state",
        lambda _: {"LoadState": "loaded", "ActiveState": "active", "InvocationID": p["invocation"]},
    )
    monkeypatch.setattr(m, "_unit_proof", lambda *a: p | {"invocation": "f" * 32})
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *a: pytest.fail("signaled replacement"))
    with pytest.raises(m.UnknownOutcome):
        m._drain_unit(None, lane, "gateway", p, lambda: None)
    assert not (lane.root / "cleanup-gateway-drained.json").exists()


def test_gateway_drain_failure_leaves_storage_untouched(tmp_path, monkeypatch):
    services = resources(tmp_path)
    lane = make_lane(tmp_path)
    monkeypatch.setattr(m, "_unit_proof", lambda b, candidate, k: snapshot(candidate, k))
    proof = services.capture(lane)
    calls = []

    def fail(b, candidate, k, p, g):
        g()
        calls.append(k)
        raise m.UnknownOutcome("missing gateway stopped ACK")

    monkeypatch.setattr(m, "_drain_unit", fail)
    with pytest.raises(m.UnknownOutcome):
        services.remove(lane, proof, lambda: None)
    assert calls == ["gateway"]


@pytest.mark.parametrize("fault", ["bad-label", "persistent", "dropin", "sigkill", "other-uds"])
def test_foreign_service_rejected(tmp_path, monkeypatch, fault):
    lane = make_lane(tmp_path)
    k = "storage"
    svc = m._KINDS[k]
    unit = svc.unit(lane)
    pid = os.getpid()
    state = {
        "Names": unit,
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "Description": f"Ear mapped C32 {lane.plan.claim} storage.service",
        "Transient": "yes",
        "FragmentPath": str(m._fragment(unit)),
        "DropInPaths": "",
        "KillMode": "process",
        "SendSIGKILL": "no",
        "TimeoutStopUSec": "infinity",
        "Restart": "on-failure",
        "NoNewPrivileges": "yes",
        "Job": "",
        "InvocationID": "a" * 32,
        "ControlGroup": "/x/" + unit,
        "MainPID": str(pid),
        "ExecMainPID": str(pid),
    }
    state.update(
        {
            "bad-label": {"Description": "other claim"},
            "persistent": {"Transient": "no"},
            "dropin": {"DropInPaths": "/other"},
            "sigkill": {"SendSIGKILL": "yes"},
            "other-uds": {},
        }[fault]
    )
    monkeypatch.setattr(m, "_state", lambda _: state)
    monkeypatch.setattr(svc, "_verify_unit", lambda *a: None)
    backend = SimpleNamespace(
        _socket_spec=lambda _: SimpleNamespace(listener_pid=lambda _: pid + 1)
    )
    with pytest.raises(m.UnknownOutcome):
        m._unit_proof(backend, lane, k)


def test_never_initialized_refuses_unloaded_fragment_or_residue(tmp_path, monkeypatch):
    services = resources(tmp_path)
    monkeypatch.setattr(services, "_socket_absent", lambda _: None)
    monkeypatch.setattr(
        m,
        "_list",
        lambda verb, field: (
            {"ear_c32_000000000000000000000001_gateway.service"}
            if verb == "list-unit-files"
            else set()
        ),
    )
    with pytest.raises(m.UnknownOutcome):
        services.uninitialized_absent("alpha")
    monkeypatch.setattr(m, "_list", lambda *a: set())
    assert services.uninitialized_absent("alpha")
    (tmp_path / "alpha").mkdir()
    with pytest.raises(m.UnknownOutcome):
        services.uninitialized_absent("alpha")


@pytest.mark.skipif(
    os.getenv("EAR_RUN_FRESH_PURGE_SYSTEMD") != "1",
    reason="opt-in local disposable user-manager proof",
)
def test_real_transient_instances_and_unix_listener_drain(tmp_path, monkeypatch):
    # Two *test-only* stock-shaped user units, not the mapped Gateway payload.
    # A clean child exit simulates the stock ACK path separately covered by its
    # own tests. The third, unrelated socket is never closed or removed.
    lane = make_lane(tmp_path)
    services = resources(tmp_path)
    backend = services.backend
    sockdir = tmp_path / "socks"
    sockdir.mkdir(mode=0o700)
    peer = os.getuid() + 1
    os.setxattr(sockdir, "system.posix_acl_access", _peer_acl(7, peer, 1))
    backend.inventory.storage_socket_root = sockdir
    backend.inventory.api_host_uid = peer
    spec = m.SocketSpec(sockdir, peer, True)
    backend._socket_spec = lambda candidate: spec
    helper = tmp_path / "fixture.py"
    helper.write_text(
        """import os,signal,sys,time
from contextlib import nullcontext
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from provision_lane_socket import SocketSpec
root,k,path,peer=sys.argv[2:]
stop=False
def done(*args):
 global stop
 stop=True
signal.signal(signal.SIGTERM,done)
ctx=SocketSpec(Path(path),int(peer),True).listen('alpha') if k=='storage' else nullcontext()
with ctx as listener:
 if listener: listener.sock.listen(16)
 Path(root,k+'-up').touch()
 until=time.monotonic()+30
 while not stop and time.monotonic()<until: time.sleep(.02)
 if stop:
  time.sleep(.1)
  Path(root,k+"-joined").touch()
"""
    )

    def disposable(k):
        class Disposable(m.mapped._DrainingServices):
            no_new_privileges = k == "storage"

            @staticmethod
            def unit(lane):
                return "ear_drain_fixture_" + lane.plan.claim + "_" + k + ".service"

            @staticmethod
            def argv(lane):
                return [
                    sys.executable,
                    "-I",
                    "-B",
                    str(helper),
                    str(Path(m.__file__).parent),
                    str(lane.root),
                    k,
                    str(sockdir),
                    str(peer),
                ]

        return Disposable()

    kinds = {k: disposable(k) for k in m._KINDS}
    monkeypatch.setattr(m, "_KINDS", kinds)

    @contextmanager
    def live(candidate, check):
        pid = int(m._state(kinds["gateway"].unit(candidate))["MainPID"])
        yield {"wrapper": m.mapped._pid_identity(m.mapped._process(pid))}

    backend._gateway_verification = live
    # Let fixtures self-expire on test failure; no blind stop/kill cleanup.
    with socket.socket(socket.AF_UNIX) as other:
        other.bind(str(sockdir / "other.sock"))
        other.listen()
        for k, svc in kinds.items():
            svc(lane)
            until = time.monotonic() + 5
            while not (lane.root / (k + "-up")).exists():
                assert time.monotonic() < until
                time.sleep(0.02)
        proof = services.capture(lane)
        # A slow writer must release both shared locks and yield. The next pass
        # can prove the original exit code even if the process exited in between.
        monkeypatch.setattr(m, "_DRAIN_SLICE", 0)
        with pytest.raises(m.DrainPending):
            services.remove(lane, proof, lambda: None)
        with services._quiet():
            assert not (lane.root / "storage-joined").exists()
        time.sleep(0.25)
        monkeypatch.setattr(m, "_DRAIN_SLICE", 2)
        services.remove(lane, proof, lambda: None)
        assert services.absent(lane, proof)
        services.remove(lane, proof, lambda: None)
        assert services.absent(lane, proof) and (sockdir / "other.sock").exists()
        assert all((lane.root / (k + "-joined")).is_file() for k in kinds)
