"""Only explicit provisioning may create an account-bound material DB."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier

import pytest
from ear_contracts.source_material import Material
from ear_materials import Inbox, MaterialUnavailable, Policy, Route


def test_exclusive_initialization_and_legacy_database(tmp_path):
    main = tmp_path / "materials.sqlite3"
    with pytest.raises(MaterialUnavailable):
        Inbox.open_bound(tmp_path, "acct-a")
    assert not main.exists()
    barrier = Barrier(2)

    def initialize(name):
        barrier.wait(timeout=8)
        try:
            Inbox.initialize_bound(tmp_path, name)
        except MaterialUnavailable:
            return None
        return name

    with ThreadPoolExecutor(2) as pool:
        winners = [w for w in pool.map(initialize, ("acct-a", "acct-b")) if w]
    assert len(winners) == 1
    name = winners[0]
    assert Inbox.open_bound(tmp_path, name).claim_remote("gps", max_bytes=1) is None
    with pytest.raises(MaterialUnavailable):
        Inbox.initialize_bound(tmp_path, name)
    with pytest.raises(MaterialUnavailable):
        Inbox.open_bound(tmp_path, "someone-else")
    with pytest.raises(MaterialUnavailable):
        Inbox(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir(mode=0o700)
    Inbox(legacy)
    for op in (Inbox.initialize_bound, Inbox.open_bound):
        with pytest.raises(MaterialUnavailable):
            op(legacy, "acct-a")
    assert Inbox(legacy).claim_remote("gps", max_bytes=1) is None


def test_bound_queue_identity_checked_on_each_connection(tmp_path):
    roots = [tmp_path / name for name in ("a", "b")]
    for root in roots:
        root.mkdir(mode=0o700)
    a, b = (Inbox.initialize_bound(root, root.name) for root in roots)
    policy = Policy([Route(source="demo", kind="gps", versions=(1,), target="gps", max_bytes=8)])
    mat = Material(
        kind="gps",
        version=1,
        material_id="one",
        captured_at="2026-01-01T00:00:00Z",
        media_type="application/octet-stream",
    )
    a.accept("demo", mat, BytesIO(b"a"), policy)
    b.accept("demo", mat, BytesIO(b"b"), policy)
    held = a.claim_remote("gps", max_bytes=1)
    assert held is not None and held[1] == b"a"
    main = roots[0] / "materials.sqlite3"
    parked = roots[0] / "parked"
    assert main.resolve().parent == roots[0].resolve() and not parked.exists()
    main.rename(parked)
    with pytest.raises(MaterialUnavailable):
        a.claim_remote("gps", max_bytes=1)
    assert not main.exists()
    other = roots[1] / "materials.sqlite3"
    assert other.resolve().parent == roots[1].resolve() and not main.exists()
    other.rename(main)
    with pytest.raises(MaterialUnavailable):
        a.complete_remote("gps", held[0].id, held[2])
    with pytest.raises(MaterialUnavailable):
        Inbox.open_bound(roots[0], "a")
    assert not other.exists() and main.parent == roots[0]
    main.rename(other)
    assert not main.exists() and parked.parent == roots[0]
    parked.rename(main)
    Inbox.open_bound(roots[0], "a").complete_remote("gps", held[0].id, held[2])
    assert b.claim_remote("gps", max_bytes=1) is not None


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TABLE material_remote_claims_v1",
        "DELETE FROM material_tick_clock_v1",
        "ALTER TABLE materials_v1 ADD COLUMN unexpected",
        "DROP TABLE material_binding_v1",
    ],
)
def test_open_bound_rejects_damage_without_repair(tmp_path, damage):
    inbox = Inbox.initialize_bound(tmp_path, "acct")
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        db.execute(damage)
        before = list(db.iterdump())
    with pytest.raises(MaterialUnavailable):
        Inbox.open_bound(tmp_path, "acct")
    with pytest.raises(MaterialUnavailable):
        inbox.claim_remote("gps", max_bytes=1)
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert list(db.iterdump()) == before


def test_orphan_journal_is_not_adopted(tmp_path):
    orphan = tmp_path / "materials.sqlite3-wal"
    orphan.write_bytes(b"synthetic orphan")
    with pytest.raises(MaterialUnavailable):
        Inbox.initialize_bound(tmp_path, "acct")
    assert (
        orphan.read_bytes() == b"synthetic orphan" and not (tmp_path / "materials.sqlite3").exists()
    )
