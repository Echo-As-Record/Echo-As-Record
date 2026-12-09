"""Real local brokers only with an explicit binary; never use an ambient NATS URL."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import socket
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
from ear_storage.consumer_broker import ConsumerBroker
from ear_storage.relay import JetStreamPublisher
from nats.aio.client import Client
from nats.errors import Error as NatsError

from deploy.portable.jetstream import BrokerRefused, prepare_new_broker

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def runtime(monkeypatch):
    if os.geteuid() == 0:
        if os.environ.get("EAR_PORTABLE_TEST_NATS_SERVER"):
            pytest.fail("explicit broker validation requires a non-root owner")
        pytest.skip("portable broker preparation requires a non-root owner")
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    monkeypatch.syspath_prepend(str(ROOT / "deploy/account-runtime"))
    import provision_accounts
    import provision_local

    return provision_accounts, provision_local


def plan(runtime, subject, port):
    return runtime[0].Plan(
        subject=subject,
        claim=secrets.token_hex(12),
        fingerprint="0" * 64,
        binding_token=secrets.token_urlsafe(32),
        pg_password=secrets.token_urlsafe(32),
        nats_token=secrets.token_urlsafe(32),
        storage_port=1024,
        gateway_port=1025,
        nats_port=port,
    )


def test_fresh_only_private_materialization(tmp_path, runtime):
    item = plan(runtime, "alpha", 45432)
    pool = tmp_path / "broker pool"
    pool.mkdir(mode=0o700)
    conf = prepare_new_broker(pool, item)
    assert conf == pool / "alpha/server.conf"
    assert stat.S_IMODE(conf.stat().st_mode) == 0o600
    for directory in (conf.parent, conf.parent / "data"):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert not list((conf.parent / "data").iterdir())
    old = conf.stat()
    with pytest.raises(BrokerRefused):
        prepare_new_broker(pool, item)
    assert conf.stat().st_ino == old.st_ino and conf.stat().st_mtime_ns == old.st_mtime_ns


@pytest.mark.parametrize("bad", ["public", "alias", "alias-parent", "writable-parent", "grammar"])
def test_refuse_pool_without_side_effects(tmp_path, runtime, bad):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    pool = private
    if bad == "public":
        pool.chmod(0o755)
    elif bad == "alias":
        pool = tmp_path / "alias"
        pool.symlink_to(private, target_is_directory=True)
    elif bad == "grammar":
        pool = tmp_path / 'unsafe"pool'
        pool.mkdir(mode=0o700)
    else:
        pool = private / "nested"
        pool.mkdir(mode=0o700)
        if bad == "alias-parent":
            alias = tmp_path / "alias"
            alias.symlink_to(private, target_is_directory=True)
            pool = alias / "nested"
        else:
            private.chmod(0o777)
    with pytest.raises(BrokerRefused):
        prepare_new_broker(pool, plan(runtime, "alpha", 45432))
    assert not (pool / "alpha").exists()


@pytest.mark.parametrize("bad", ["symlink", "partial", "occupied"])
def test_never_adopt_an_existing_lane(tmp_path, runtime, bad):
    lane = tmp_path / "alpha"
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    if bad == "symlink":
        lane.symlink_to(other, target_is_directory=True)
    else:
        lane.mkdir(mode=0o700)
        if bad == "occupied":
            (lane / "server.conf").write_text("unrelated sentinel")
    with pytest.raises(BrokerRefused):
        prepare_new_broker(tmp_path, plan(runtime, "alpha", 45432))
    assert not list(other.iterdir()) and not (lane / "data").exists()
    if bad == "occupied":
        assert (lane / "server.conf").read_text() == "unrelated sentinel"


@pytest.mark.parametrize(
    "update", [{"nats_token": 'bad"token'}, {"nats_port": 1024}, {"subject": ".."}]
)
def test_reject_invalid_plan_without_credential_diagnostic(tmp_path, runtime, update, capsys):
    invalid = plan(runtime, "alpha", 45432).model_copy(update=update)
    with pytest.raises(BrokerRefused, match=r"^invalid private broker binding$"):
        prepare_new_broker(tmp_path, invalid)
    assert not list(tmp_path.iterdir()) and capsys.readouterr() == ("", "")


def test_partial_io_failure_never_returns_a_config_or_retries(tmp_path, runtime, monkeypatch):
    item = plan(runtime, "alpha", 45432)

    def refused(_fd):
        raise OSError("synthetic durability failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", refused)
        with pytest.raises(BrokerRefused):
            prepare_new_broker(tmp_path, item)
    assert not (tmp_path / "alpha/server.conf").exists()
    with pytest.raises(BrokerRefused):
        prepare_new_broker(tmp_path, item)
    assert not (tmp_path / "alpha/server.conf").exists()


@pytest.fixture
def binary():
    raw = os.environ.get("EAR_PORTABLE_TEST_NATS_SERVER")
    if raw is None:
        pytest.skip("set EAR_PORTABLE_TEST_NATS_SERVER to a trusted nats-server 2.11.x executable")
    path = Path(raw)
    assert path.is_absolute() and path.is_file() and os.access(path, os.X_OK)
    return path


@contextmanager
def running(binary, conf, endpoint):
    # A socket responding at a planned port is NOT proof of broker ownership.
    # Wait for THIS child's ports file before sending any synthetic credential.
    proc = subprocess.Popen(
        [str(binary), "-c", str(conf), "--ports_file_dir", str(conf.parent)],
        cwd=conf.parent,
        env={},
        umask=0o077,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ports = conf.parent / f"{binary.name}_{proc.pid}.ports"
        until = time.monotonic() + 6
        while not ports.is_file():
            if proc.poll() is not None or time.monotonic() >= until:
                pytest.fail("isolated broker failed before establishing its listener")
            time.sleep(0.03)
        effective = json.loads(ports.read_bytes())
        if effective != {"nats": [endpoint]}:
            pytest.fail("broker reported an unexpected listener set")
        assert proc.poll() is None
        yield
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=4)
            pytest.fail("isolated broker did not stop cleanly")


def test_real_broker_refuses_occupied_plan_port(tmp_path, runtime, binary):
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        item = plan(runtime, "collision", occupied.getsockname()[1])
        conf = prepare_new_broker(tmp_path, item)
        run = subprocess.run(
            [str(binary), "-c", str(conf)],
            cwd=conf.parent,
            env={},
            umask=0o077,
            timeout=5,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        assert run.returncode != 0
        # The materializer never probes (or hands a token to) the occupying process.
        occupied.settimeout(0.1)
        with pytest.raises(TimeoutError):
            occupied.accept()


async def deny(cfg, token):
    async def quiet(_error):
        pass

    nc = Client()
    try:
        async with asyncio.timeout(3):
            with pytest.raises(NatsError, match="Authorization Violation"):
                await nc.connect(
                    servers=list(cfg.servers), token=token, allow_reconnect=False, error_cb=quiet
                )
    finally:
        await nc.close()


async def publish(cfg, subject, data, msg_id):
    publisher = JetStreamPublisher(cfg)
    try:
        return await publisher.publish(subject, data, msg_id)
    finally:
        await publisher.close()


def test_two_real_ear_brokers_deny_foreign_and_recover_separately(tmp_path, runtime, binary):
    # Keep both reservations until both plans are selected; neither a failed
    # bind nor an occupied port ever triggers rebind, adoption or publication.
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(2)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        plans = [
            plan(runtime, name, s.getsockname()[1])
            for name, s in zip(("a", "b"), sockets, strict=True)
        ]
        configs = [prepare_new_broker(tmp_path, item) for item in plans]
    a, b = [
        runtime[1].relay_config(runtime[0].Lane(item, tmp_path / item.subject)) for item in plans
    ]
    assert a.destination != b.destination and a.stream == b.stream and a.prefix == b.prefix
    subject = a.prefix + ".data_changed.rule.extraction"
    durable = "c_" + "0" * 48
    filters = [subject, a.prefix + ".reevaluation_requested.rule.extraction"]
    ca, cb = ConsumerBroker(a), ConsumerBroker(b)
    with running(binary, configs[1], b.servers[0]):
        with running(binary, configs[0], a.servers[0]):
            for own, peer in ((a, b), (b, a)):
                asyncio.run(deny(own, peer.token))
                asyncio.run(deny(own, None))
            for cfg, client, data in ((a, ca, b"alpha"), (b, cb, b"beta")):
                ack = asyncio.run(publish(cfg, subject, data, "same-id"))
                assert ack.seq == 1 and not ack.duplicate
                assert asyncio.run(publish(cfg, subject, data, "same-id")).duplicate
                client.call("create", durable=durable, start_seq=1, filters=filters)
            foreign = cb.call("fetch", durable=durable, timeout=1)
            assert foreign.data == b"beta"
            cb.call("ack", reply=foreign.reply)
        # No re-provisioning or repair. Restart the SAME broker from its private file store.
        with running(binary, configs[0], a.servers[0]):
            ca.call("verify")
            saved = ca.call("fetch", durable=durable, timeout=1)
            assert saved.data == b"alpha"
            ca.call("ack", reply=saved.reply)
            assert cb.call("fetch", durable=durable, timeout=0.2) is None
            assert asyncio.run(publish(a, subject, b"next", "next-id")).seq == 2
            assert cb.call("fetch", durable=durable, timeout=0.2) is None
