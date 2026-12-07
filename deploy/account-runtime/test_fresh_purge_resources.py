"""Cross-stage/retry, standby claim, named resource and ledger acceptance."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import postgres_server  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fresh_purge_ledger as ledger
    from test_fresh_lane_purge import _fixture, config, local, provision, purge
finally:
    sys.path.pop(0)


def test_failed_mapped_preflight_after_realistic_checkpoint_no_data_removed(tmp_path, monkeypatch):
    inv, root, parts, opts, trace = _fixture(tmp_path, monkeypatch)
    parts["mapped"].capture_failure = True
    with pytest.raises(purge.PurgeBlocked, match="mapped_preflight"):
        purge.purge_fresh_lane(inv, **opts)
    assert root.is_dir() and [item for item in trace if item.startswith("remove:")] == [
        "remove:services"
    ]
    assert all(p.live for n, p in parts.items() if n != "services")
    parts["mapped"].capture_failure = False
    retry = opts.copy()
    retry["revision"] = 6
    purge.purge_fresh_lane(inv, **retry)
    assert trace.count("remove:services") == 1 and trace.count("capture:database") == 1
    state = json.loads(next(opts["journal_root"].glob("*.json")).read_bytes())
    assert state["capture_revision"] == 4 and state["revision"] == 6 and state["cleared"]
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **opts)
    # A lost final CAS may repeat verification, never reuse its erase manifest.
    root.mkdir(mode=0o700)
    retry["revision"] = 7
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **retry)
    assert root.is_dir()


@pytest.mark.parametrize(
    "variant", ["ok", "wrong-claim", "sibling-claim", "seed-swapped", "nonempty-extraction"]
)
def test_claimed_standby_and_empty_host_extraction_dir(tmp_path, monkeypatch, variant):
    inv, root, parts, opts, _ = _fixture(tmp_path, monkeypatch)
    raw = provision.read_document(root / "plan.json")
    assert raw is not None
    # Standby assignment receipt plus source inode (promoted by atomic rename).
    raw["standby_database"] = True
    (root / "plan.json").write_bytes(provision._encode(raw))
    info = root.stat()
    seed = {
        "claim": raw["claim"],
        "pg_password": raw["pg_password"],
        "fingerprint": raw["fingerprint"],
        "device": info.st_dev,
        "inode": info.st_ino + int(variant == "seed-swapped"),
    }
    provision.write_document(root / "standby-db.json", seed)
    (root / "extraction-state").mkdir(mode=0o700)
    if variant == "nonempty-extraction":
        (root / "extraction-state" / "unknown").touch()
    pool = provision._standby_pool(root.parent)
    pool.mkdir(mode=0o700)
    claims = pool / "claims"
    claims.mkdir(mode=0o700)
    saved = {
        "version": 1,
        "claim": raw["claim"],
        "subject": "alpha",
        "fingerprint": raw["fingerprint"],
    }
    provision.write_document(
        claims / "alpha.json",
        saved | {"claim": "b" * 24 if variant == "wrong-claim" else raw["claim"]},
    )
    provision.write_document(
        claims / "other.json",
        saved
        | {"subject": "other", "claim": raw["claim"] if variant == "sibling-claim" else "c" * 24},
    )
    available = pool / "available"
    available.mkdir(mode=0o700)
    provision.write_document(
        available / "standby-db.json", seed | {"claim": "d" * 24, "inode": available.stat().st_ino}
    )
    previous = [p.read_bytes() for p in (claims / "other.json", available / "standby-db.json")]
    if variant == "ok":
        purge.purge_fresh_lane(inv, **opts)
        assert not root.exists() and not (claims / "alpha.json").exists()
        assert previous == [
            p.read_bytes() for p in (claims / "other.json", available / "standby-db.json")
        ]
    else:
        with pytest.raises(purge.PurgeBlocked):
            purge.purge_fresh_lane(inv, **opts)
        assert all(p.live for p in parts.values()) and (claims / "alpha.json").exists()


@pytest.mark.parametrize(
    "unknown",
    [
        "ok",
        "257-peers",
        "orphan-broker",
        "orphan-net",
        "orphan-volume",
        "orphan-db",
        "orphan-role",
        "no-pg-pin",
    ],
)
def test_pending_absence_ledger(tmp_path, monkeypatch, unknown):
    inv, root, parts, opts, _ = _fixture(tmp_path, monkeypatch, never=True)
    opts.update(never_initialized=False, pending_without_plan=True)
    peer = root.parent / "bravo"
    peer.mkdir(mode=0o700)
    plan = provision.Plan(
        subject="bravo",
        claim="a" * 24,
        storage_port=5321,
        gateway_port=5322,
        nats_port=5323,
        pg_password="p" * 43,
        nats_token="n" * 43,
        binding_token="t" * 43,
        fingerprint=provision._mapped_fingerprint(inv, opts["mapped_resource_root"]),
    )
    provision.write_document(peer / "plan.json", plan.model_dump(mode="json"))
    c = {"container_id": "a" * 64}
    net = {"network_id": "b" * 64}
    (peer / "nats").mkdir(mode=0o700)
    for path, val in (
        (peer / "broker.json", c),
        (peer / "nats/container.json", c),
        (peer / "nats/network.json", net),
    ):
        provision.write_document(path, val)
    catalog = [(plan, c["container_id"], net["network_id"])]
    if unknown == "257-peers":
        for i in range(1, 257):
            subject = f"p{i}"
            member = plan.model_copy(
                update={
                    "subject": subject,
                    "claim": f"{i:024x}",
                    "storage_port": 12000 + 3 * i,
                    "gateway_port": 12001 + 3 * i,
                    "nats_port": 12002 + 3 * i,
                }
            )
            cid, nid = f"{2 * i:064x}", f"{2 * i + 1:064x}"
            directory = root.parent / subject
            directory.mkdir(mode=0o700)
            (directory / "nats").mkdir(mode=0o700)
            for name, value in (
                ("plan.json", member.model_dump(mode="json")),
                ("broker.json", {"container_id": cid}),
                ("nats/container.json", {"container_id": cid}),
                ("nats/network.json", {"network_id": nid}),
            ):
                file = directory / name
                file.write_bytes(provision._encode(value))
                file.chmod(0o600)
            catalog.append((member, cid, nid))
    from contextlib import nullcontext

    class Database:
        @staticmethod
        def _connection():
            return nullcontext(object())

        @staticmethod
        def _inspect(conn, lane):
            if unknown == "no-pg-pin":
                raise provision.UnknownOutcome("no pin")

    monkeypatch.setattr(ledger, "FreshDatabase", lambda _: Database())
    monkeypatch.setattr(
        ledger,
        "_catalog",
        lambda _: (
            {entry.name + "_owner" for entry, _, _ in catalog}
            | ({"orphan"} if unknown == "orphan-role" else set()),
            {entry.name for entry, _, _ in catalog}
            | ({"orphan"} if unknown == "orphan-db" else set()),
        ),
    )
    monkeypatch.setattr(local, "_broker_target", lambda _: object())
    monkeypatch.setattr(local, "_verify_broker_container", lambda *a, **kw: None)
    monkeypatch.setattr(local, "_verify_octopus_network", lambda *a, **kw: None)
    monkeypatch.setattr(local, "_inspect", lambda *a, **kw: {})

    def docker(*args, **kw):
        if args[0] == "ps":
            s = "\n".join(
                f"{cid}|{entry.name}_nats|{entry.claim}|octopus-rootless"
                for entry, cid, _ in catalog
            )
            key = "orphan-broker"
        elif args[0] == "network":
            s = "\n".join(
                f"{nid}|{entry.name}_nats_net|{entry.claim}|octopus-rootless"
                for entry, _, nid in catalog
            )
            key = "orphan-net"
        else:
            s = ""
            key = "orphan-volume"
        if key == unknown:
            s += f"\n{'c' * 64}|ear_c32_orphan|bad|octopus-rootless"
        return SimpleNamespace(stdout=s.strip(), returncode=0)

    monkeypatch.setattr(local, "_docker", docker)
    if unknown in {"ok", "257-peers"}:
        purge.purge_fresh_lane(inv, **opts)
        assert not parts["devices"].live and not parts["mapped"].live
    else:
        with pytest.raises(purge.PurgeBlocked, match="pending_ledger"):
            purge.purge_fresh_lane(inv, **opts)
        assert parts["devices"].live and parts["mapped"].live
    assert (peer / "plan.json").exists()


@pytest.mark.postgres
def test_cluster_inventory_includes_renamed_resources_and_cross_db_owners(tmp_path, request):
    options = conninfo_to_dict(request.getfixturevalue("postgres_server"))
    options.pop("connect_timeout")
    inv = config(tmp_path, dsn=make_conninfo("", **options)).inventory
    assert inv

    def create(s):
        root = provision.child_directory(inv.managed_runtime_resources_directory, s)
        lane = provision.Lane(provision._plan(root / "plan.json", s, inv), root)
        local._database(inv, lane, lambda: None)
        return lane

    a, b = create("first"), create("second")
    db = ledger.FreshDatabase(inv)
    proof = db.capture(a)
    peerrole = sql.Identifier(b.plan.name + "_owner")
    with local.psycopg.connect(
        make_conninfo(local.admin_dsn(inv), dbname=a.plan.name), autocommit=True
    ) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA alien AUTHORIZATION {}").format(peerrole))
    with pytest.raises(provision.UnknownOutcome):
        db.remove(a, proof, lambda: None)
    with db._connection() as conn:
        role = sql.Identifier(a.plan.name + "_owner")
        conn.execute(sql.SQL("ALTER ROLE {} RENAME TO outside_claim").format(role))
        conn.execute(
            sql.SQL("ALTER DATABASE {} RENAME TO outside_database").format(
                sql.Identifier(a.plan.name)
            )
        )
        roles, databases = ledger._catalog(conn)
        assert "outside_claim" in roles and "outside_database" in databases
    with pytest.raises(provision.UnknownOutcome):
        db.absent(a, proof)


def test_control_bind_alias_blocks_before_service_or_data_removal(tmp_path, monkeypatch):
    from ear_api.interaction_paths import _Mount

    inv, root, parts, opts, trace = _fixture(tmp_path, monkeypatch)
    mounts = purge.tree._mounts()
    _, (dev, logical) = purge.tree._coordinates(root, mounts, private=True)
    # A second host-visible bind of the same files via an unrelated backup path.
    alias = _Mount(dev, logical / "nats", tmp_path / "independent-backup-view")
    monkeypatch.setattr(purge.tree, "_mounts", lambda: mounts | {max(mounts) + 1: alias})
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **opts)
    assert trace == [] and root.is_dir() and all(p.live for p in parts.values())


def test_empty_mapped_preflight_failure_never_erases_device_data(tmp_path, monkeypatch):
    inv, root, parts, opts, trace = _fixture(tmp_path, monkeypatch, never=True)
    parts["mapped"].capture_failure = True
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **opts)
    assert not root.exists() and trace == ["capture:devices", "capture:mapped"]
    assert parts["devices"].live and parts["mapped"].live
