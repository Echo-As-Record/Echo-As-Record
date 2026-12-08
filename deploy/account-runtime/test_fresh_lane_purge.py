"""Single-owner cleanup seam; never accepts an external database or Docker context."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from modules.core.storage.tests.conftest import postgres_server  # noqa: F401

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fresh_lane_purge as purge
    import fresh_purge_broker as broker
    import fresh_purge_tree as tree
    from fresh_purge_database import FreshDatabase
    from test_provision_accounts import config, local, provision
finally:
    sys.path.pop(0)


class Probe:
    def __init__(self, kind, trace):
        self.kind, self.trace = kind, trace
        self.live = True
        self.capture_failure = False
        self.fail_once = False
        self.lie = False

    def capture(self, lane):
        self.trace.append("capture:" + self.kind)
        if self.capture_failure:
            raise ValueError("synthetic sensitive diagnostic")
        assert self.live
        return {"pin": self.kind}

    def remove(self, lane, proof, guard):
        guard()
        self.trace.append("remove:" + self.kind)
        assert proof == {"pin": self.kind}
        if not self.lie:
            self.live = False
        if self.fail_once:
            self.fail_once = False
            raise ValueError("lost acknowledgement")

    def absent(self, lane, proof):
        return not self.live

    post_erase_absent = absent

    def uninitialized_absent(self, subject):
        return not self.live

    def remove_uninitialized(self, subject, guard):
        guard()
        self.live = False


def _fixture(tmp, monkeypatch, *, never=False):
    inv = config(tmp).inventory
    assert inv is not None
    inv = inv.model_copy(
        update={
            "nats_docker_mode": "octopus-rootless",
            "api_host_uid": 110000,
            "storage_socket_root": tmp / "s",
        }
    )
    control = inv.managed_runtime_resources_directory
    mapped = tmp / "mapped"
    mapped.mkdir(mode=0o700)
    journal = control.parent / ("." + control.name + "-purge-v1")
    journal.mkdir(mode=0o700)
    fp = provision._mapped_fingerprint(inv, mapped)
    root = control / "alpha"
    trace = []
    parts = {n: Probe(n, trace) for n in ("services", "devices", "mapped", "broker", "database")}
    monkeypatch.setattr(purge, "FreshDatabase", lambda _: parts["database"])
    monkeypatch.setattr(purge, "FreshBroker", lambda _: parts["broker"])
    if not never:
        root.mkdir(mode=0o700)
        raw = provision.Plan(
            subject="alpha",
            fingerprint=fp,
            claim="a" * 24,
            storage_port=5101,
            gateway_port=5102,
            nats_port=5103,
            binding_token="x" * 43,
            nats_token="y" * 43,
            pg_password="z" * 43,
        )
        provision.write_document(root / "plan.json", raw.model_dump(mode="json"))
        provision.write_document(root / "layout-attempt.json", {"version": 1, "claim": raw.claim})
        (root / "identities").mkdir(mode=0o700)
        provision.write_document(root / "identities/api_user.json", {"token": "k" * 43})
        provision.write_document(
            root / "publication-attempt.json",
            {
                "version": 1,
                "claim": raw.claim,
                "storage_digest": hashlib.sha256(("k" * 43).encode()).hexdigest(),
            },
        )
    else:
        parts["services"].live = False
    opts: dict[str, Any] = dict(
        logical_subject="alpha",
        physical_subject="alpha",
        revision=4,
        journal_root=journal,
        mapped_resource_root=mapped,
        guard=lambda: None,
        services=parts["services"],
        mapped=parts["mapped"],
        devices=parts["devices"],
        never_initialized=never,
    )
    return inv, root, parts, opts, trace


def test_all_proofs_first_resume_after_lost_ack_and_recheck(tmp_path, monkeypatch):
    inv, root, parts, opts, trace = _fixture(tmp_path, monkeypatch)
    raw = provision.read_document(root / "plan.json")
    assert raw
    peer = root.parent / "peer"
    peer.mkdir(mode=0o700)
    provision.write_document(
        peer / "plan.json",
        raw
        | {
            "subject": "peer",
            "claim": "b" * 24,
            "storage_port": 5201,
            "gateway_port": 5202,
            "nats_port": 5203,
        },
    )
    preserved = (peer / "plan.json").read_bytes()
    parts["mapped"].fail_once = True
    with pytest.raises(purge.PurgeBlocked, match="fresh_purge_mapped"):
        purge.purge_fresh_lane(inv, **opts)
    assert (
        trace[:6]
        == [
            "capture:services",
            "capture:devices",
            "capture:broker",
            "capture:database",
            "remove:services",
            "capture:mapped",
        ]
        and root.is_dir()
    )
    purge.purge_fresh_lane(inv, **opts)
    assert not root.exists() and preserved == (peer / "plan.json").read_bytes()
    assert trace.count("remove:services") == 1 and trace.count("remove:mapped") == 2
    purge.purge_fresh_lane(inv, **opts)
    saved = next(opts["journal_root"].glob("*.json")).read_text()
    assert json.loads(saved)["cleared"] is True
    assert all(raw[name] not in saved for name in ("pg_password", "nats_token", "binding_token"))
    parts["database"].live = True
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **opts)


@pytest.mark.parametrize(
    "issue",
    ["claim", "port", "unknown", "symlink", "hardlink", "type", "capture", "guard", "not_removed"],
)
def test_unproved_resources_never_report_removed(tmp_path, monkeypatch, issue):
    inv, root, parts, opts, trace = _fixture(tmp_path, monkeypatch)
    if issue in {"claim", "port"}:
        p = root.parent / "peer"
        p.mkdir(mode=0o700)
        raw = provision.read_document(root / "plan.json")
        assert raw
        provision.write_document(
            p / "plan.json",
            raw
            | {
                "subject": "peer",
                "claim": "b" * 24 if issue == "port" else raw["claim"],
                "storage_port": 5101 if issue == "port" else 5201,
                "gateway_port": 5202,
                "nats_port": 5203,
            },
        )
    if issue == "unknown":
        (root / "operator-backups").mkdir()
    if issue == "symlink":
        (root / "services.json").symlink_to(root.parent)
    if issue == "hardlink":
        os.link(root / "plan.json", root / "services.json")
    if issue == "type":
        os.mkfifo(root / "services.json", mode=0o600)
    if issue == "capture":
        parts["database"].capture_failure = True
    if issue == "guard":
        opts["guard"] = lambda: False
    if issue == "not_removed":
        parts["services"].lie = True
    with pytest.raises(purge.PurgeBlocked) as err:
        purge.purge_fresh_lane(inv, **opts)
    assert "sensitive" not in str(err.value) and root.is_dir()
    assert not any(x.startswith("remove:") for x in trace) or trace[-1] == "remove:services"


def test_partial_tree_erase_recovers_without_plan(tmp_path, monkeypatch):
    inv, root, parts, opts, _ = _fixture(tmp_path, monkeypatch)
    scan = tree.scan

    def interrupted(path, pin, **kw):
        if kw.get("erase"):
            # Simulate crash after deleting an exact disposable manifest member.
            assert (root / "plan.json").resolve() == tmp_path / "resources/alpha/plan.json"
            (root / "plan.json").unlink()
            raise OSError("lost power")
        return scan(path, pin, **kw)

    monkeypatch.setattr(tree, "scan", interrupted)
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **opts)
    monkeypatch.setattr(tree, "scan", scan)
    purge.purge_fresh_lane(inv, **opts)
    assert not root.exists() and not any(p.live for p in parts.values())


def test_uninitialized_requires_authority_and_mapped_device_cleanup(tmp_path, monkeypatch):
    inv, root, parts, opts, _ = _fixture(tmp_path, monkeypatch, never=True)
    unjustified = opts.copy()
    unjustified["never_initialized"] = False
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **unjustified)
    purge.purge_fresh_lane(inv, **opts)
    assert not root.exists() and not parts["devices"].live and not parts["mapped"].live
    parts["mapped"].live = True
    with pytest.raises(purge.PurgeBlocked):
        purge.purge_fresh_lane(inv, **opts)


def test_sealed_tree_rejects_replacement_before_erasing(tmp_path):
    root = tmp_path / "one"
    root.mkdir(mode=0o700)
    provision.write_document(root / "plan.json", {"example": 1})
    pin = tree.root_pin(root)
    sealed = set(tree.scan(root, pin))
    # Keep the old inode pinned to avoid a legitimate filesystem inode-number reuse.
    with (root / "plan.json").open("rb"):
        assert (root / "plan.json").resolve() == tmp_path / "one/plan.json"
        (root / "plan.json").unlink()
        provision.write_document(root / "plan.json", {"replacement": True})
        with pytest.raises(provision.UnknownOutcome):
            tree.scan(root, pin, sealed=sealed)
    assert (root / "plan.json").exists()


@pytest.mark.postgres
def test_real_disposable_pg_exclusivity_replacement_and_session_drain(tmp_path, request):
    options = conninfo_to_dict(request.getfixturevalue("postgres_server"))
    options.pop("connect_timeout")
    inv = config(tmp_path, dsn=make_conninfo("", **options)).inventory
    assert inv is not None
    control = inv.managed_runtime_resources_directory

    def create(subject):
        root = provision.child_directory(control, subject)
        plan = provision._plan(root / "plan.json", subject, inv)
        lane = provision.Lane(plan, root)
        dsn = local._database(inv, lane, lambda: None)
        return lane, dsn

    one, dsn = create("alpha")
    other, _ = create("bravo")
    db = FreshDatabase(inv)
    proof = db.capture(one)
    peer = db.capture(other)
    role = sql.Identifier(one.plan.name + "_owner")
    foreign = sql.Identifier(other.plan.name)
    with db._connection() as conn:
        conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(foreign, role))
        with pytest.raises(provision.UnknownOutcome):
            db.remove(one, proof, lambda: None)
        conn.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM {}").format(foreign, role))
    with local.psycopg.connect(dsn) as inflight:
        assert inflight.execute("SELECT 1").fetchone() == (1,)
        with pytest.raises(provision.UnknownOutcome):
            db.remove(one, proof, lambda: None)
        assert inflight.execute("SELECT 1").fetchone() == (1,)
    db.remove(one, proof, lambda: None)
    db.remove(one, proof, lambda: None)
    assert db.absent(one, proof) and not db.absent(other, peer)
    with db._connection() as conn:
        conn.execute(sql.SQL("CREATE ROLE {}").format(role))
    with pytest.raises(provision.UnknownOutcome):
        db.remove(one, proof, lambda: None)


@pytest.mark.parametrize(
    "kind", ["shared_mount", "stopped_net", "shared_volume", "peer_claim", "distinct"]
)
def test_broker_refuses_cross_account_or_external_references(tmp_path, monkeypatch, kind):
    lane = provision.Lane(
        provision.Plan(
            subject="a",
            claim="a" * 24,
            fingerprint="b" * 64,
            binding_token="x" * 43,
            pg_password="y" * 43,
            nats_token="z" * 43,
            storage_port=5101,
            gateway_port=5102,
            nats_port=5103,
        ),
        tmp_path / "a",
    )
    cid, nid, peer = "1" * 64, "2" * 64, "3" * 64

    def run(_, *args):
        if args[:1] == ("ps",):
            return "\n".join([cid, peer])
        if args[:2] == ("volume", "ls"):
            return "peer-volume"
        if args[:2] == ("volume", "inspect"):
            out = [
                "local",
                {"device": str(lane.root / "nats/data")} if kind == "shared_volume" else {},
                {},
                str(tmp_path / "volumes/peer"),
            ]
        else:
            out = [
                peer,
                [
                    {
                        "Type": "bind",
                        "Source": str(
                            lane.root.parent if kind == "shared_mount" else tmp_path / "b"
                        ),
                    }
                ],
                nid if kind == "stopped_net" else "bridge",
                {},
                lane.plan.claim if kind == "peer_claim" else "",
            ]
        return "\n".join(json.dumps(item) for item in out)

    b = broker.FreshBroker(None)
    monkeypatch.setattr(b, "_run", run)
    if kind == "distinct":
        b._exclusive(None, lane, cid, nid)
    else:
        with pytest.raises(provision.UnknownOutcome):
            b._exclusive(None, lane, cid, nid)
