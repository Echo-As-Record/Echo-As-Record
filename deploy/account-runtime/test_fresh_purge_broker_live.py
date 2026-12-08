"""Loopback-only real two-broker disposal. Not a vm-octopus UID/daemon test."""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from nats.aio.client import Client
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import postgres_server  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fresh_lane_purge as coordinator
    from fresh_purge_broker import FreshBroker
    from fresh_purge_database import FreshDatabase
    from test_fresh_lane_purge import Probe, provision
    from test_provision_octopus import _inventory, _lane, local
finally:
    sys.path.pop(0)


@pytest.mark.nats
@pytest.mark.parametrize(
    "combined",
    [False, pytest.param(True, marks=pytest.mark.postgres)],
    ids=["broker", "postgres-and-brokers"],
)
def test_remove_one_real_jetstream_id_and_dedicated_network(
    tmp_path, monkeypatch, request, combined
):
    if os.getenv("EAR_RUN_NATS_TESTS") != "1":
        pytest.skip("opt-in local disposable JetStream")
    assert os.geteuid() != 0 and not any(
        os.getenv(k)
        for k in ("DOCKER_HOST", "DOCKER_CONTEXT", "EAR_NATS_TEST_DSN", "EAR_POSTGRES_TEST_DSN")
    )
    real = local._broker_target("system")
    run = local._docker
    image = run("image", "inspect", "--format", "{{.Id}}", "nats:2.11-alpine", target=real)
    assert image.returncode == 0
    opts = {}
    if combined:
        pg = conninfo_to_dict(request.getfixturevalue("postgres_server"))
        pg.pop("connect_timeout")
        opts = {"dsn": make_conninfo("", **pg)}
    inv = _inventory(tmp_path, image=image.stdout.strip(), **opts)
    mapped_root = tmp_path / "api-resources"
    mapped_root.mkdir(mode=0o700)
    control = inv.managed_runtime_resources_directory
    journal = control.parent / ("." + control.name + "-purge-v1")
    journal.mkdir(mode=0o700)
    pg_proofs = []
    peer_dsn = ""
    if combined:
        inv = inv.model_copy(update={"api_host_uid": 110000, "storage_socket_root": tmp_path / "s"})

        def create(subject):
            root = provision.child_directory(control, subject)
            from unittest.mock import Mock

            plan = provision._plan(
                root / "plan.json", subject, inv, layout=Mock(resource_root=mapped_root)
            )
            lane = provision.Lane(plan, root)
            dsn = local._database(inv, lane, lambda: None)
            entries = local._identities(dsn, lane, lambda: None)
            provision.write_document(
                root / "layout-attempt.json", {"version": 1, "claim": plan.claim}
            )
            provision.write_document(
                root / "publication-attempt.json",
                {
                    "version": 1,
                    "claim": plan.claim,
                    "storage_digest": hashlib.sha256(
                        entries["api_user"]["token"].encode()
                    ).hexdigest(),
                },
            )
            return lane, dsn

        a, _ = create("purge-a")
        b, peer_dsn = create("purge-b")
        pg_proofs = [FreshDatabase(inv).capture(lane) for lane in (a, b)]
        with local.psycopg.connect(peer_dsn) as conn:
            conn.execute("CREATE TABLE peer_sentinel(i integer)")
            conn.execute("INSERT INTO peer_sentinel VALUES (17)")
    else:
        a, b = (_lane(inv, n) for n in ("purge-a", "purge-b"))
    target = local._DockerTarget(
        "octopus-rootless", real.socket, real.broker_user, real.socket_identity
    )
    names = {name: lane.plan.claim for lane in (a, b) for name in local._octopus_names(lane)}
    ids = {}
    for lane in (a, b):
        c, n = local._octopus_names(lane)
        assert local._inspect(c, target=real) is None and local._inspect_network(n, real) is None

    def scoped(*args, target):
        # Route only to the explicit local daemon and these random fixture IDs.
        # Enumerations are constrained to the two freshly owned test resources;
        # broad discovery is covered with synthetic peer/volume rejection tests.
        creating = None
        if args[:1] == ("create",):
            creating = args[args.index("--name") + 1]
        if args[:2] == ("network", "create"):
            creating = args[-1]
        if creating:
            assert creating in names and creating not in ids
            assert (
                f"ear.c32.claim={names[creating]}" in args and "--pull=never" in args
                if args[0] == "create"
                else f"ear.c32.claim={names[creating]}" in args
            )
        elif args[:1] == ("ps",):
            from subprocess import CompletedProcess

            items = []
            for lane in (a, b):
                name = local._octopus_names(lane)[0]
                if (cid := ids.get(name)) and run(
                    "container", "inspect", "--format", "{{.Id}}", cid, target=real
                ).returncode == 0:
                    items.append(cid)
            return CompletedProcess([], 0, "\n".join(items), "")
        elif args[:2] == ("volume", "ls"):
            from subprocess import CompletedProcess

            return CompletedProcess([], 0, "", "")  # Fixture never creates a named volume.
        elif args[0] in {"stop", "rm", "start"} or args[:2] == ("network", "rm"):
            assert args[-1] in ids.values()
            which = next(name for name, ident in ids.items() if ident == args[-1])
            kind = "network" if args[:2] == ("network", "rm") else "container"
            fmt = (
                '{{.Name}}|{{index .Labels "ear.c32.claim"}}'
                if kind == "network"
                else '{{.Name}}|{{index .Config.Labels "ear.c32.claim"}}'
            )
            proof = run(kind, "inspect", "--format", fmt, args[-1], target=real)
            assert (
                proof.returncode == 0
                and proof.stdout.strip().lstrip("/") == which + "|" + names[which]
            )
        else:
            assert args[:2] in {("network", "inspect"), ("container", "inspect")} and (
                args[-1] in names or args[-1] in ids.values()
            )
        reply = run(*args, target=real)
        if creating and reply.returncode == 0:
            ids[creating] = local._resource_id(reply.stdout.strip())
        return reply

    async def retained(*, publish=False):
        cfg = local.relay_config(b)
        client = Client()
        await client.connect(
            servers=list(cfg.servers), token=cfg.token, allow_reconnect=False, connect_timeout=2
        )
        try:
            js = client.jetstream(timeout=2)
            topic = cfg.prefix + ".data_changed.rule.extraction"
            if publish:
                await js.publish(topic, b"bravo-only fixture")
            assert (await js.get_last_msg(cfg.stream, topic)).data == b"bravo-only fixture"
        finally:
            await client.close()

    monkeypatch.setattr(local, "_docker", scoped)
    try:
        for lane in (a, b):
            stock = (
                replace(lane, plan=lane.plan.model_copy(update={"fingerprint": inv.fingerprint()}))
                if combined
                else lane
            )
            local._broker(inv, stock, lambda: None, target=target)
        adapter = FreshBroker(inv)
        monkeypatch.setattr(FreshBroker, "_target", lambda self: target)
        proof = adapter.capture(a)
        asyncio.run(retained(publish=True))
        if combined:
            trace = []
            args: dict[str, Any] = dict(
                logical_subject=a.plan.subject,
                physical_subject=a.plan.subject,
                revision=4,
                journal_root=journal,
                mapped_resource_root=mapped_root,
                guard=lambda: None,
                services=Probe("services", trace),
                devices=Probe("devices", trace),
                mapped=Probe("mapped", trace),
            )
            coordinator.purge_fresh_lane(inv, **args)
            coordinator.purge_fresh_lane(
                inv, **args
            )  # Simulate lost final directory acknowledgement.
            assert not a.root.exists() and b.root.is_dir() and adapter.absent(a, proof)
            db = FreshDatabase(inv)
            assert db.absent(a, pg_proofs[0]) and not db.absent(b, pg_proofs[1])
            with local.psycopg.connect(peer_dsn) as conn:
                assert conn.execute("SELECT i FROM peer_sentinel").fetchall() == [(17,)]
        else:
            adapter.remove(a, proof, lambda: None)
            assert adapter.absent(a, proof)
            adapter.remove(a, proof, lambda: None)
        asyncio.run(retained())
    finally:
        # Scope cleanup even if provisioning or the test assertion failed.
        for lane in (a, b):
            c, n = local._octopus_names(lane)
            if c in ids and local._inspect(ids[c], target=target) is not None:
                assert scoped("stop", "--timeout=-1", ids[c], target=target).returncode == 0
                assert scoped("rm", ids[c], target=target).returncode == 0
            if n in ids and local._inspect_network(ids[n], target) is not None:
                assert scoped("network", "rm", ids[n], target=target).returncode == 0
