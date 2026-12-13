"""Synthetic audio only; no source or file names from a real account."""

import base64
import hashlib
import sqlite3
from contextlib import contextmanager
from io import BytesIO
from uuid import uuid4

import pytest
from ear_contracts.source_material import Material
from ear_materials import (
    Inbox,
    InvalidPayload,
    MaterialConflict,
    MaterialRejected,
    MaterialUnavailable,
    Policy,
    Route,
)
from ear_materials.originals import CHUNK_SIZE, OriginalRequest, OriginalScope, validate_response

A, B = "phone:synthetic-a", "phone:synthetic-b"
AUDIO = "recording_audio"
DATA = bytes(range(256)) * 257
START = "2026-01-01T00:00:00Z"


def add(inbox, mid="one", *, source=A, kind=AUDIO, at=START, payload=DATA):
    meta = Material(kind=kind, version=1, material_id=mid, captured_at=at, media_type="audio/mp4")
    policy = Policy(
        [Route(source=source, kind=kind, versions=(1,), target="test", max_bytes=len(DATA))]
    )
    return inbox.accept(source, meta, BytesIO(payload), policy)


def run(inbox, op="list", *, sources: set[str] | frozenset[str] | None = frozenset({A}), **kwargs):
    request = OriginalRequest.model_validate({"op": op, **kwargs})
    return validate_response(
        request, inbox.originals(request, sources=None if sources is None else set(sources))
    )


@pytest.mark.parametrize("remote", [True, False])
def test_delivery_retains_only_audio_and_delete_preserves_replay(tmp_path, remote):
    inbox = Inbox(tmp_path)
    rid = add(inbox).id
    extra = add(inbox, kind="other").id
    assert run(inbox, "detail", id=rid) == {
        "id": rid,
        "source": A,
        "kind": AUDIO,
        "version": 1,
        "media_type": "audio/mp4",
        "captured_at": START,
        "ended_at": None,
        "size": len(DATA),
        "state": "accepted",
    }
    with pytest.raises(MaterialConflict):
        run(inbox, "delete", id=rid)
    for ident in (rid, extra):
        if remote:
            result = inbox.claim_remote("test", max_bytes=len(DATA))
            assert result is not None and result[0].id == ident and result[1] == DATA
            if ident == rid:
                with pytest.raises(MaterialConflict):
                    run(inbox, "delete", id=rid)
            inbox.complete_remote("test", ident, result[2])
            inbox.complete_remote("test", ident, result[2])
        else:
            assert inbox.deliver_once("test", lambda *_: None) == "dispatched"
    inbox = Inbox.open_existing(tmp_path)
    assert run(inbox, "detail", id=rid)["state"] == "dispatched"
    chunks = [
        run(inbox, "chunk", id=rid, offset=i, length=min(CHUNK_SIZE, len(DATA) - i))
        for i in range(0, len(DATA), CHUNK_SIZE)
    ]
    assert b"".join(base64.b64decode(c["data"]) for c in chunks) == DATA
    with pytest.raises(MaterialRejected):
        run(inbox, "chunk", id=rid, offset=len(DATA) - 1, length=2)
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute("SELECT payload FROM materials_v1 WHERE id=?", (extra,)).fetchone() == (
            None,
        )
    for _ in range(2):
        assert run(inbox, "delete", id=rid) == {}
    assert run(inbox) == {"items": [], "next_before": None}
    replay = add(inbox)
    assert (replay.id, replay.duplicate, replay.state) == (rid, True, "dispatched")
    with pytest.raises(MaterialConflict):
        add(inbox, payload=b"different")
    meta = Material(
        kind=AUDIO, version=1, material_id="one", captured_at=START, media_type="audio/mp4"
    )
    assert inbox.receipt(A, meta, size=len(DATA), sha256=hashlib.sha256(DATA).hexdigest()) == replay
    assert inbox.receipt_metadata(sources={A}, kinds={AUDIO}, before=None)["items"][0]["id"] == rid
    assert run(inbox)["items"] == []
    for op, args in [("detail", {}), ("chunk", {"length": 1})]:
        with pytest.raises(MaterialRejected):
            run(inbox, op, id=rid, **args)


def test_latest_first_with_ties_fractional_seconds_and_deleted_cursor(tmp_path):
    inbox = Inbox(tmp_path)
    first = add(inbox, "f", at="2026-01-01T00:00:00.000002Z").id
    ties = sorted(
        [add(inbox, mid, at="2026-01-01T00:00:00.000001Z").id for mid in ("a", "b")], reverse=True
    )
    last = add(inbox, "last").id
    add(inbox, "other", source=B)
    for _ in range(5):
        inbox.deliver_once("test", lambda *_: None)
    page = run(inbox, sources={A, B}, source=A, limit=2)
    assert [r["id"] for r in page["items"]] == [first, ties[0]]
    assert page["next_before"] == ties[0]
    run(inbox, "delete", id=ties[0])
    page = run(inbox, before=ties[0], limit=2)
    assert [r["id"] for r in page["items"]] == [ties[1], last]
    assert page["next_before"] is None


def test_source_authorization_for_each_operation_and_cursor(tmp_path):
    inbox = Inbox.initialize_bound(tmp_path, "bound")
    rid = add(inbox, source=B).id
    other = add(inbox, kind="other").id
    for _ in range(2):
        inbox.deliver_once("test", lambda *_: None)
    assert run(inbox, sources=set())["items"] == run(inbox)["items"] == []
    for forbidden in (rid, other, str(uuid4())):
        for op, args in [("detail", {}), ("chunk", {"length": 1}), ("delete", {})]:
            with pytest.raises(MaterialRejected):
                run(inbox, op, id=forbidden, **args)
        with pytest.raises(MaterialRejected):
            run(inbox, before=forbidden)
    with pytest.raises(MaterialRejected):
        run(inbox, sources={A, B}, source=A, before=rid)
    with pytest.raises(MaterialRejected):
        run(inbox, source=B)
    with pytest.raises(MaterialRejected):
        run(inbox, sources=None)
    assert run(Inbox.open_bound(tmp_path, "bound"), "detail", id=rid, sources={B})["source"] == B
    with pytest.raises(MaterialUnavailable):
        Inbox.open_existing(tmp_path)


def test_prevalidated_connection_reuses_existing_transaction(tmp_path):
    class AccountInbox(Inbox):
        @contextmanager
        def _connect(self, *, initialize=False, readonly=False):
            with super()._connect(initialize=initialize, readonly=readonly) as db:
                db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                assert db.execute("SELECT DISTINCT source FROM materials_v1").fetchone()[0] == A
                yield db

    inbox = Inbox(tmp_path)
    rid = add(inbox).id
    inbox.deliver_once("test", lambda *_: None)
    account = AccountInbox.open_existing(tmp_path)
    with pytest.raises(MaterialRejected):
        run(account, sources=None)
    account._sources_verified = True
    assert run(account, sources=None)["items"][0]["id"] == rid
    assert run(account, "delete", id=rid, sources=None) == {}
    assert run(inbox)["items"] == []


@pytest.mark.parametrize("remote", [True, False])
def test_non_device_audio_keeps_previous_lifecycle(tmp_path, remote):
    inbox = Inbox(tmp_path)
    source = "managed:test"
    rid = add(inbox, source=source).id
    assert not run(inbox, sources={source})["items"]
    if remote:
        result = inbox.claim_remote("test", max_bytes=len(DATA))
        assert result is not None
        inbox.complete_remote("test", rid, result[2])
    else:
        assert inbox.deliver_once("test", lambda *_: None) == "dispatched"
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute("SELECT payload,state FROM materials_v1").fetchone() == (
            None,
            "dispatched",
        )
    with pytest.raises(MaterialRejected):
        run(inbox, "delete", id=rid, sources={source})


def test_rejection_not_retained(tmp_path):
    def reject(*_):
        raise InvalidPayload

    inbox = Inbox(tmp_path)
    rid = add(inbox).id
    assert inbox.deliver_once("test", reject) == "rejected"
    with pytest.raises(MaterialRejected):
        run(inbox, "delete", id=rid)
    assert not run(inbox)["items"]
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        assert db.execute("SELECT payload,state FROM materials_v1").fetchone() == (None, "rejected")


@pytest.mark.parametrize(
    "field,value",
    [("size", 1), ("payload", b"wrong"), ("metadata", "{}"), ("material_id", "changed")],
)
def test_chunks_reject_corrupt_payload_or_metadata(tmp_path, field, value):
    inbox = Inbox(tmp_path)
    rid = add(inbox).id
    with sqlite3.connect(tmp_path / "materials.sqlite3") as db:
        db.execute(f"UPDATE materials_v1 SET {field}=?", (value,))
    with pytest.raises(MaterialUnavailable):
        run(inbox, "chunk", id=rid, offset=0, length=1)


def test_existing_never_creates_repairs_or_accepts_unsafe_writes(tmp_path):
    path = tmp_path / "materials.sqlite3"
    with pytest.raises(MaterialUnavailable):
        Inbox.open_existing(tmp_path)
    assert not path.exists()
    inbox = Inbox(tmp_path)
    rid = add(inbox).id
    inbox.deliver_once("test", lambda *_: None)
    existing = Inbox.open_existing(tmp_path)
    unsafe = tmp_path / "materials.sqlite3-journal"
    unsafe.symlink_to(tmp_path / "missing")
    with pytest.raises(MaterialUnavailable):
        run(existing, "delete", id=rid)
    unsafe.unlink()
    assert run(existing, "detail", id=rid)["state"] == "dispatched"
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE material_tick_clock_v1")
    with pytest.raises(MaterialUnavailable):
        Inbox.open_existing(tmp_path)
    with pytest.raises(MaterialUnavailable):
        run(existing, "delete", id=rid)
    with sqlite3.connect(path) as db:
        assert (
            db.execute(
                "SELECT name FROM sqlite_schema WHERE name='material_tick_clock_v1'"
            ).fetchone()
            is None
        )
    assert path.parent == tmp_path.resolve()
    path.rename(tmp_path / "saved")
    with pytest.raises(MaterialUnavailable):
        run(existing, "delete", id=rid)
    assert not path.exists()
    Inbox(tmp_path)
    with pytest.raises(MaterialUnavailable):
        run(existing)


def test_generic_originals_without_a_processor(tmp_path):
    scope = OriginalScope(prefix="sensor:", kinds=("reading", "snapshot"))
    inbox = Inbox(tmp_path, original_scope=scope)
    source = "sensor:example"
    sources = {source}
    material = Material(
        kind="reading",
        version=2,
        material_id="reading-1",
        captured_at=START,
        media_type="application/octet-stream",
    )

    def store(data=DATA):
        return inbox.store_original(
            source,
            material,
            BytesIO(data),
            size=len(DATA),
            sha256=hashlib.sha256(DATA).hexdigest(),
            max_bytes=len(DATA),
        )

    with pytest.raises(MaterialRejected):
        store(b"z" * len(DATA))
    receipt = store()
    assert receipt.state == "dispatched"
    assert inbox.deliver_once("originals", lambda *_: pytest.fail("unexpected job")) == "idle"
    assert run(Inbox.open_existing(tmp_path), sources=sources)["items"] == []
    inbox = Inbox.open_existing(tmp_path, original_scope=scope)
    item = run(inbox, "detail", sources=sources, id=receipt.id)
    assert item["kind"] == "reading" and item["version"] == 2
    assert run(inbox, sources=sources, kind="reading")["items"] == [item]
    assert run(inbox, sources=sources, kind="snapshot")["items"] == []
    assert run(inbox, "chunk", sources=sources, id=receipt.id, length=3)["data"] == "AAEC"
    assert run(inbox, "delete", sources=sources, id=receipt.id) == {}
    assert store().duplicate and run(inbox, sources=sources)["items"] == []
    # The same scope also works with an existing single-destination delivery.
    queued = add(inbox, "queued", kind="snapshot", source=source)
    assert inbox.deliver_once("test", lambda *_: None) == "dispatched"
    assert run(inbox, sources=sources, kind="snapshot")["items"][0]["id"] == queued.id


def test_reference_survives_restart_and_protects_original(tmp_path):
    inbox = Inbox(tmp_path)
    rid = add(inbox).id
    assert inbox.deliver_once("test", lambda *_: "hold") == "dispatched"
    inbox = Inbox.open_existing(tmp_path)
    digest = hashlib.sha256(DATA).hexdigest()
    for source, sha in [(B, digest), (A, "0" * 64)]:
        with pytest.raises(MaterialUnavailable):
            inbox.copy_reference("test", source, rid, sha, len(DATA), BytesIO())
    for _ in range(2):
        out = BytesIO()
        inbox.copy_reference("test", A, rid, digest, len(DATA), out)
        assert out.getvalue() == DATA
    request = OriginalRequest(op="delete", id=rid)
    for finished in (None, lambda *_: False):
        with pytest.raises(MaterialConflict):
            inbox.originals(request, sources={A}, finished=finished)
    assert (
        inbox.originals(request, sources={A}, finished=lambda src, ident: (src, ident) == (A, rid))
        == {}
    )
    assert run(inbox, "delete", id=rid) == {}
    with pytest.raises(MaterialUnavailable):
        inbox.copy_reference("test", A, rid, digest, len(DATA), BytesIO())


def test_equal_device_suffix_does_not_merge_authorities(tmp_path):
    inbox = Inbox(tmp_path)
    desktop = "desktop:synthetic-a"
    ids = {src: add(inbox, source=src).id for src in (A, desktop, "external:synthetic-a")}
    for _ in ids:
        assert inbox.deliver_once("test", lambda *_: None) == "dispatched"
    assert {r["id"] for r in run(inbox, sources=set(ids))["items"]} == {ids[A], ids[desktop]}
    with pytest.raises(MaterialRejected):
        run(inbox, "delete", id=ids[desktop])
    assert run(inbox, "detail", id=ids[desktop], sources={desktop})["source"] == desktop
