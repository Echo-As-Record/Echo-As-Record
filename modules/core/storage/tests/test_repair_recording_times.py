"""A scoped metadata repair keeps the entire related recording referentially intact."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from ear_storage import AuthOperator, PostgresStorage, StorageService, bootstrap, migrate
from ear_storage.http import create_app
from ear_storage_client import AppendRaw, Context, Query, TimeRange
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_sequential

from modules.core.storage.scripts.repair_recording_times import Mode, generate_sql

from .test_api_gateway_integration import loopback

START = datetime(2026, 11, 25, 22, 30, tzinfo=UTC)
END = START + timedelta(hours=1)
SHIFT = timedelta(hours=5)


def _fixture():
    recording = make_sequential(
        "audio_ref",
        {"upstream": {"service": "ear", "import_scope": "1125_range_verified_transcript"}},
        start=START,
        end=END,
    )
    speaker = make_sequential("local_speaker", {"audio_ref_id": recording.id}, start=START, end=END)
    transcript = make_sequential(
        "transcript_segment",
        {"audio_ref_id": recording.id, "local_speaker_id": speaker.id, "text": "合成片段"},
        start=START + timedelta(seconds=1),
        end=START + timedelta(seconds=2),
    )
    unrelated = make_sequential("transcript_segment", {"text": "合成对照"}, start=START)
    return (recording, speaker, transcript), unrelated


def _manifest(records) -> bytes:
    return json.dumps(
        {
            "schema": 1,
            "correction_id": "synthetic-repair",
            "offset_seconds": 18000,
            "records": {
                r.data_type: [
                    [
                        r.id,
                        r.event_start.isoformat().replace("+00:00", "Z"),
                        r.event_end.isoformat().replace("+00:00", "Z"),
                    ]
                ]
                for r in records
            },
        }
    ).encode()


def _sql(raw: bytes, mode: Mode) -> str:
    return generate_sql(raw, hashlib.sha256(raw).hexdigest(), mode=mode)


def _exec(dsn, statement):
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(statement)


def test_manifest_rejects_wrong_digest_and_unexpected_types():
    raw = _manifest(_fixture()[0])
    with pytest.raises(ValueError, match="digest"):
        generate_sql(raw, "bad", mode="apply")
    with pytest.raises(ValueError, match="manifest contract"):
        _sql(raw.replace(b'"audio_ref"', b'"feedback"'), "check")


@pytest.mark.postgres
def test_repair_once_retains_identity_payload_and_undoes(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn)
    store = PostgresStorage(pg_dsn)
    records, unrelated = _fixture()
    client = store.client("adapter")
    client.write([AppendRaw(i) for i in (*records, unrelated)], Context.system()).check()
    originals = {r.id: store.get(r.id) for r in (*records, unrelated)}
    raw = _manifest(records)
    outbox = store.outbox()
    seq = store.commit_seq
    revisions = {r.data_type: store.type_revision(r.data_type) for r in records}
    _exec(pg_dsn, _sql(raw, "check"))
    assert store.commit_seq == seq
    token = AuthOperator(pg_dsn).issue_principal("adapter", read_types=list(revisions)).token
    with (
        loopback(create_app(StorageService(pg_dsn))) as client_url,
        RemoteStorageClient(token, client_url) as remote,
        remote.snapshot(),
        pytest.raises(psycopg.Error, match="snapshots"),
    ):
        _exec(pg_dsn, _sql(raw, "apply"))
    _exec(pg_dsn, _sql(raw, "apply"))
    _exec(pg_dsn, _sql(raw, "apply"))
    assert store.commit_seq == seq + 1
    for r in records:
        old, new = originals[r.id], store.get(r.id)
        assert old is not None and new is not None
        assert new == old.model_copy(
            update={
                "event_start": r.event_start + SHIFT,
                "event_end": r.event_end + SHIFT,
            }
        )
        assert store.type_revision(r.data_type) == revisions[r.data_type] + 1
    assert store.get(unrelated.id) == originals[unrelated.id]
    assert store.outbox() == outbox
    assert [
        r.id
        for r in store.query(
            Query(
                "audio_ref",
                time=TimeRange(
                    START + SHIFT,
                    END + SHIFT,
                ),
            )
        ).items
    ] == [records[0].id]
    assert store.query(Query("audio_ref", time=TimeRange(START, END))).items == ()
    _exec(pg_dsn, _sql(raw, "revert"))
    assert {r.id: store.get(r.id) for r in (*records, unrelated)} == originals
    assert store.outbox() == outbox


@pytest.mark.postgres
def test_extra_related_row_blocks_whole_repair(pg_dsn):
    migrate(pg_dsn)
    bootstrap(pg_dsn)
    store = PostgresStorage(pg_dsn)
    records, _ = _fixture()
    raw = _manifest(records)
    ambient = make_sequential("ambient_sound", {"audio_ref_id": records[0].id}, start=START)
    store.client("adapter").write(
        [AppendRaw(r) for r in (*records, ambient)], Context.system()
    ).check()
    before = store.commit_seq
    with pytest.raises(psycopg.Error, match="outside the manifest"):
        _exec(pg_dsn, _sql(raw, "apply"))
    assert store.commit_seq == before
    recording = store.get(records[0].id)
    assert recording is not None
    assert recording.event_start == START
