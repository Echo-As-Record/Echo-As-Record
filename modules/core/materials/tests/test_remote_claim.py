"""Trusted remote delivery: commit before handoff, never replay uncertain work."""

import hashlib
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier
from typing import cast

import pytest
from ear_contracts.source_material import MAX_MATERIAL_BYTES, Material
from ear_materials import Inbox, MaterialRejected, MaterialUnavailable, Policy, Route


def submit(inbox, ident, target="gps", payload=b"point"):
    source = "test:synthetic"
    item = Material(
        kind="sample",
        version=1,
        material_id=ident,
        media_type="application/octet-stream",
        captured_at="2026-01-01T00:00:00Z",
    )
    policy = Policy(
        [Route(source=source, kind=item.kind, versions=(1,), target=target, max_bytes=50)]
    )
    return inbox.accept(source, item, BytesIO(payload), policy)


def forbidden(*_):
    pytest.fail("durable remote claim must exclude local delivery")


def test_lost_reply_persists_and_exact_ack_repeats(tmp_path):
    inbox = Inbox(tmp_path)
    first = submit(inbox, "first")
    second = submit(inbox, "second")
    submit(inbox, "other", "independent")
    result = inbox.claim_remote("gps", max_bytes=5)
    assert result is not None
    job, payload, secret = result
    assert (job.source, job.target, job.id, job.material.material_id, payload) == (
        "test:synthetic",
        "gps",
        first.id,
        "first",
        b"point",
    )
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute("SELECT token_digest FROM material_remote_claims_v1").fetchone() == (
            hashlib.sha256(secret.encode()).digest(),
        )
    assert all(secret.encode() not in p.read_bytes() for p in tmp_path.iterdir() if p.is_file())
    inbox = Inbox(tmp_path)
    for target, ident, token in (
        ("other", job.id, secret),
        ("gps", second.id, secret),
        ("gps", job.id, "x" * 43),
        ("gps", job.id, ""),
    ):
        with pytest.raises(MaterialRejected):
            inbox.complete_remote(target, ident, token)
    assert submit(inbox, "first").state == "accepted"
    with pytest.raises(MaterialUnavailable):
        inbox.claim_remote("gps", max_bytes=20)
    assert inbox.deliver_once("gps", forbidden) == "busy"
    assert inbox.deliver_once("independent", lambda *_: None) == "dispatched"
    inbox.complete_remote("gps", first.id, secret)
    assert submit(inbox, "first").state == "dispatched"
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute(
            "SELECT payload FROM materials_v1 WHERE id=?", (first.id,)
        ).fetchone() == (None,)
    next_claim = inbox.claim_remote("gps", max_bytes=10)
    assert next_claim is not None
    another, _, next_secret = next_claim
    assert another.id == second.id and next_secret != secret
    Inbox(tmp_path).complete_remote("gps", first.id, secret)  # lost ACK; must not clear next job
    assert inbox.deliver_once("gps", forbidden) == "busy"
    with pytest.raises(MaterialRejected):
        inbox.complete_remote("gps", second.id, secret)
    inbox.complete_remote("gps", second.id, next_secret)
    assert inbox.claim_remote("gps", max_bytes=10) is None


def test_concurrent_claim_and_ack(tmp_path):
    inbox = Inbox(tmp_path)
    submit(inbox, "one")
    submit(inbox, "two")
    barrier = Barrier(4)

    def race(_):
        competitor = Inbox(tmp_path)
        barrier.wait(timeout=10)
        try:
            return competitor.claim_remote("gps", max_bytes=10)
        except MaterialUnavailable:
            return None

    with ThreadPoolExecutor(4) as pool:
        wins = [r for r in pool.map(race, range(4)) if r is not None]
        assert len(wins) == 1
        job, _, token = wins[0]
        assert job.material.material_id == "one"
        assert (
            list(pool.map(lambda _: inbox.complete_remote("gps", job.id, token), range(4)))
            == [None] * 4
        )
    seen = Counter()

    def local(job, stream):
        seen[job.material.material_id] += 1
        with pytest.raises(MaterialUnavailable):
            Inbox(tmp_path).claim_remote("gps", max_bytes=10)

    assert inbox.deliver_once("gps", local) == "dispatched"
    assert seen == {"two": 1}
    assert inbox.claim_remote("gps", max_bytes=10) is None


def test_bounds_and_integrity_failure_do_not_claim(tmp_path):
    inbox = Inbox(tmp_path)
    first = submit(inbox, "first")
    submit(inbox, "small", payload=b"x")
    for bad in (0, True, -1, 1.0, MAX_MATERIAL_BYTES + 1):
        with pytest.raises(ValueError):
            inbox.claim_remote("gps", max_bytes=cast(int, bad))
    with pytest.raises(MaterialUnavailable):
        inbox.claim_remote("gps", max_bytes=1)
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        db.execute("UPDATE materials_v1 SET payload=? WHERE id=?", (b"other", first.id))
    with pytest.raises(MaterialUnavailable):
        inbox.claim_remote("gps", max_bytes=5)
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM material_remote_claims_v1").fetchone() == (0,)
        db.execute("UPDATE materials_v1 SET payload=? WHERE id=?", (b"point", first.id))
    claim = inbox.claim_remote("gps", max_bytes=5)
    assert claim is not None and claim[0].id == first.id


def test_ticket_is_consumed_once_even_on_idle_and_across_targets(tmp_path, monkeypatch):
    op = "a" * 32
    monkeypatch.setattr("ear_materials.inbox.time.time", lambda: 1000.5)
    inbox = Inbox(tmp_path)
    barrier = Barrier(4)

    def use(index):
        target = ("gps", "other")[index % 2]
        barrier.wait(timeout=10)
        try:
            assert inbox.claim_remote(target, max_bytes=20, operation=op, expires=1060) is None
        except MaterialRejected:
            return "used"
        return "idle"

    with ThreadPoolExecutor(4) as pool:
        assert Counter(pool.map(use, range(4))) == {"idle": 1, "used": 3}
    submit(inbox, "later")
    with pytest.raises(MaterialRejected):
        Inbox(tmp_path).claim_remote("gps", max_bytes=20, operation=op, expires=1060)
    assert all(op.encode() not in p.read_bytes() for p in tmp_path.iterdir() if p.is_file())
    fresh = inbox.claim_remote("gps", max_bytes=20, operation="b" * 32, expires=1001)
    assert fresh is not None
    inbox.complete_remote("gps", fresh[0].id, fresh[2])
    with pytest.raises(MaterialRejected):
        inbox.claim_remote("gps", max_bytes=20, operation="b" * 32, expires=1001)


def test_ticket_expiry_collection_durable_floor_and_bound(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr("ear_materials.inbox.time.time", lambda: now)
    monkeypatch.setattr("ear_materials.inbox._MAX_TICKETS", 1)
    inbox = Inbox(tmp_path)
    op = "f" * 32
    for bad_op, bad_exp in (
        (None, 1001),
        (op, None),
        ("nothex", 1001),
        (op, True),
        (op, 1061),
        (op, 1000),
    ):
        with pytest.raises(MaterialRejected):
            inbox.claim_remote("gps", max_bytes=20, operation=bad_op, expires=bad_exp)
    assert inbox.claim_remote("gps", max_bytes=20, operation=op, expires=1001) is None
    with pytest.raises(MaterialUnavailable):
        inbox.claim_remote("gps", max_bytes=20, operation="e" * 32, expires=1060)
    now = 1001
    with pytest.raises(MaterialRejected):
        inbox.claim_remote("gps", max_bytes=20, operation=op, expires=1001)
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM material_tick_nonces_v1").fetchone() == (0,)
    now = 1000  # expired nonce is gone: wall clock rollback must not resurrect it
    with pytest.raises(MaterialUnavailable):
        Inbox(tmp_path).claim_remote("gps", max_bytes=20, operation=op, expires=1001)
    now = 1001
    assert inbox.claim_remote("gps", max_bytes=20, operation="e" * 32, expires=1002) is None
