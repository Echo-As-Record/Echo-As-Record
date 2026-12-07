"""Synthetic old Ear wire responses and a real disk-backed materials inbox."""

import io
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock
from urllib.parse import quote, unquote, urlsplit

import pytest
from ear_adapter import HttpEarSource
from ear_adapter.__main__ import main
from ear_adapter.legacy_material import LegacyMaterialHandoff
from ear_adapter.source import SourceProtocolError
from ear_adapter.testing import AUDIO_BYTES, AUDIO_FILE, FakeLocator, embedding_json
from ear_materials import Inbox, MaterialRejected, MaterialUnavailable, Receipt
from ear_storage_client import MemoryStorage, PermissionDenied, Query
from ear_storage_client.remote_errors import CommitUnknown

SOURCE = "legacy-ear:synthetic"
CAPTURE = "合成?#capture"


def _wire(make_evidence, capture_id, run="run-1"):
    raw = make_evidence(run)
    raw["capture_id"] = raw["evidence"][0]["payload"]["capture_id"] = capture_id
    return raw


def _source(evidences, embedding=embedding_json):
    source = HttpEarSource("http://127.0.0.1:1/internal", "synthetic-secret")
    calls = []

    class Response(io.BytesIO):
        status = 200

    def respond(request, **_):
        path = urlsplit(request.full_url).path
        calls.append(path)
        prefix, ident, action = path.rsplit("/", 2)
        ident = unquote(ident)
        if action == "evidence" and prefix == "/internal/api/captures":
            doc = evidences[ident]
        elif action == "embedding" and prefix == "/internal/api/evidence/speaker_resolution":
            doc = embedding(ident)
            doc["capture_id"] = next(
                cid
                for cid, raw in evidences.items()
                if any(item["ref"]["id"] == ident for item in raw["evidence"])
            )
        else:
            pytest.fail(f"unexpected source request: {path}")
        return Response(json.dumps(doc).encode())

    source._opener = Mock(open=Mock(side_effect=respond))
    return source, calls


def _rows(root):
    with closing(sqlite3.connect(root / "materials.sqlite3")) as db:
        return {
            row_id: (state, json.loads(payload) if payload else None)
            for row_id, state, payload in db.execute("SELECT id, state, payload FROM materials_v1")
        }


@pytest.fixture
def inbox_root(tmp_path):
    root = tmp_path / "materials"
    root.mkdir(mode=0o700)
    return root


def test_durable_raw_handoff_and_capture_scope(inbox_root, make_evidence, config):
    storage = MemoryStorage().client("adapter")
    raw = _wire(make_evidence, CAPTURE)
    source, calls = _source({CAPTURE: raw, "other": _wire(make_evidence, "other", "other-run")})
    writer = LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    other = writer.accept("other", source)
    receipt = writer.accept(CAPTURE, source)
    assert isinstance(receipt, Receipt) and isinstance(other, Receipt)
    assert calls[3] == f"/internal/api/captures/{quote(CAPTURE, safe='')}/evidence"
    assert writer.accept(CAPTURE, source) == Receipt(receipt.id, "accepted", True)
    assert storage.count(Query("audio_ref")) == 0
    state, payload = _rows(inbox_root)[receipt.id]
    assert state == "accepted" and payload is not None
    assert payload["evidence"] == raw  # Includes old wire fields ignored by business conversion.
    assert set(payload["embeddings"]) == {"run-1-res-1", "run-1-res-3"}
    assert payload["embeddings"]["run-1-res-1"]["ref"]["id"] == "run-1-res-1"
    assert "synthetic-secret" not in json.dumps(payload)

    calls.clear()
    consumer = LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    with pytest.raises(MaterialRejected, match="channel binding mismatch"):
        LegacyMaterialHandoff(Inbox(inbox_root), "legacy-ear:different", storage, config)
    wrong_source = LegacyMaterialHandoff(
        Inbox(inbox_root),
        "legacy-ear:different",
        storage,
        replace(config, collection_channel_id=None),
    )
    assert wrong_source.deliver_once(CAPTURE, FakeLocator()) == "idle"
    assert consumer.deliver_once(CAPTURE, FakeLocator()) == "dispatched"
    assert consumer.deliver_once(CAPTURE, FakeLocator()) == "idle"
    assert not calls
    assert _rows(inbox_root)[receipt.id] == ("dispatched", None)
    assert _rows(inbox_root)[other.id][0] == "accepted"
    assert storage.count(Query("audio_ref")) == 1
    assert storage.count(Query("transcript_segment")) == 3
    assert storage.count(Query("voiceprint")) == 2


def test_changed_late_context_has_own_identity_and_never_imports_new_audio_run(
    inbox_root, make_evidence, config
):
    storage = MemoryStorage().client("adapter")
    handoff = LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    evidences = {CAPTURE: _wire(make_evidence, CAPTURE)}
    source, calls = _source(evidences)
    assert isinstance(handoff.accept(CAPTURE, source), Receipt)
    assert handoff.deliver_once(CAPTURE, FakeLocator()) == "dispatched"
    assert handoff.accept(CAPTURE, source) == "unchanged"
    transcripts = storage.query(Query("transcript_segment", limit=10))
    initial = storage.count(Query("phone_info"))
    calls.clear()

    raw = evidences[CAPTURE] = _wire(make_evidence, CAPTURE, "new-run")
    raw["availability"][0]["state"] = "failed"  # Known audio imports bypass the readiness gate.
    snapshot = next(i for i in raw["evidence"] if i["ref"]["type"] == "context_snapshot")
    snapshot["payload"]["state"]["battery_percent"] = 71
    first = handoff.accept(CAPTURE, source)
    assert isinstance(first, Receipt)
    assert handoff.accept(CAPTURE, source) == Receipt(first.id, "accepted", True)
    snapshot["payload"]["state"]["battery_percent"] = 70
    second = handoff.accept(CAPTURE, source)
    assert isinstance(second, Receipt) and second.id != first.id
    assert len(calls) == 3 and all(path.endswith("/evidence") for path in calls)
    payload = _rows(inbox_root)[second.id][1]
    assert payload is not None and payload["context_only"] and not payload["embeddings"]
    assert snapshot in payload["evidence"]["evidence"]
    assert "new-run" not in json.dumps(payload)

    locator = Mock()
    assert handoff.deliver_once(CAPTURE, locator) == "dispatched"
    assert storage.count(Query("phone_info")) == initial + 1
    assert handoff.deliver_once(CAPTURE, locator) == "dispatched"
    assert storage.count(Query("phone_info")) == initial + 2
    assert handoff.accept(CAPTURE, source) == "unchanged"
    assert storage.query(Query("transcript_segment", limit=10)) == transcripts
    locator.locate.assert_not_called()


def test_queued_new_audio_revision_cannot_replace_the_first_import(
    inbox_root, make_evidence, config
):
    storage = MemoryStorage().client("adapter")
    handoff = LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    evidences = {CAPTURE: _wire(make_evidence, CAPTURE)}
    source, _ = _source(evidences)
    original = handoff.accept(CAPTURE, source)
    assert isinstance(original, Receipt)
    evidences[CAPTURE] = _wire(make_evidence, CAPTURE, "new-run")
    rerun = handoff.accept(CAPTURE, source)
    assert isinstance(rerun, Receipt) and original.id != rerun.id

    assert handoff.deliver_once(CAPTURE, FakeLocator()) == "dispatched"
    assert _rows(inbox_root)[rerun.id][0] == "accepted"
    before = storage.query(Query("transcript_segment", limit=10))
    locator = Mock()
    assert handoff.deliver_once(CAPTURE, locator) == "dispatched"
    assert storage.query(Query("transcript_segment", limit=10)) == before
    assert storage.count(Query("audio_ref")) == 1
    assert storage.count(Query("transcript_segment")) == 3
    locator.locate.assert_not_called()


def test_missing_audio_and_unknown_commit_do_not_ack(
    inbox_root, make_evidence, config, monkeypatch
):
    storage = MemoryStorage().client("adapter")
    handoff = LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    source, _ = _source({CAPTURE: _wire(make_evidence, CAPTURE)})
    receipt = handoff.accept(CAPTURE, source)
    assert isinstance(receipt, Receipt)
    with pytest.raises(MaterialUnavailable):
        handoff.deliver_once(CAPTURE, FakeLocator(found=False))
    assert _rows(inbox_root)[receipt.id][0] == "accepted"
    assert storage.count(Query("audio_ref")) == 0

    original = storage.write

    def lost_response(ops, context):
        original(ops, context)
        raise CommitUnknown("synthetic-request-id")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "write", lost_response)
        patch.setattr("ear_preprocessing_support.publish.time.sleep", lambda _: None)
        with pytest.raises(MaterialUnavailable):
            handoff.deliver_once(CAPTURE, FakeLocator())
    assert storage.count(Query("audio_ref")) == 1
    assert _rows(inbox_root)[receipt.id][0] == "accepted"

    restart = LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    assert restart.deliver_once(CAPTURE, FakeLocator(found=False)) == "dispatched"
    assert storage.count(Query("audio_ref")) == 1
    assert storage.count(Query("transcript_segment")) == 3


@pytest.mark.parametrize("case", ["waiting", "degraded", "hidden-embedding", "mismatched-capture"])
def test_accept_rejects_unready_or_mismatched_evidence(inbox_root, make_evidence, config, case):
    raw = _wire(make_evidence, CAPTURE)
    if case == "waiting":
        raw["analyzable"] = False
    elif case == "degraded":
        raw["availability"][0]["state"] = "partial"
    elif case == "hidden-embedding":
        raw["availability"].append({"type": "speaker_embedding", "state": "available"})
        for item in raw["evidence"]:
            if item["ref"]["type"] == "speaker_resolution":
                item["payload"]["embedding_ref"] = None
    else:
        raw["evidence"][0]["payload"]["capture_id"] = "wrong"
    source, calls = _source({CAPTURE: raw})
    handoff = LegacyMaterialHandoff(
        Inbox(inbox_root), SOURCE, MemoryStorage().client("adapter"), config
    )
    if case == "mismatched-capture":
        with pytest.raises(SourceProtocolError):
            handoff.accept(CAPTURE, source)
    else:
        assert handoff.accept(CAPTURE, source) == ("waiting" if case == "waiting" else "blocked")
    assert len(calls) == 1 and not _rows(inbox_root)


def test_accept_bounds_http_before_parsing_and_checks_embedding_identity(
    inbox_root, make_evidence, config, monkeypatch
):
    raw = _wire(make_evidence, CAPTURE)
    source, calls = _source({CAPTURE: raw})
    inbox = Inbox(inbox_root)
    handoff = LegacyMaterialHandoff(inbox, SOURCE, MemoryStorage().client("adapter"), config)
    with monkeypatch.context() as patch:
        patch.setattr("ear_adapter.legacy_material.MAX_BYTES", 1024)
        with pytest.raises(SourceProtocolError):
            handoff.accept(CAPTURE, source)
    assert len(calls) == 1
    wrong, _ = _source({CAPTURE: raw}, embedding=lambda key: {**embedding_json(key), "ref": {}})
    with pytest.raises(SourceProtocolError):
        handoff.accept(CAPTURE, wrong)
    assert not _rows(inbox_root)


def test_explicit_cli_uses_module_policy_and_separates_acceptance_and_delivery(
    tmp_path, inbox_root, make_evidence, monkeypatch, capsys
):
    storage = MemoryStorage().client("adapter")
    client = Mock(wraps=storage, close=Mock())
    remote = Mock(return_value=client)
    source, calls = _source({CAPTURE: _wire(make_evidence, CAPTURE)})
    source_factory = Mock(return_value=source)
    monkeypatch.setattr("ear_adapter.__main__.RemoteStorageClient", remote)
    monkeypatch.setattr("ear_adapter.__main__.HttpEarSource", source_factory)
    for name in ("EAR_URL", "EAR_TOKEN", "STORAGE_URL", "STORAGE_TOKEN"):
        monkeypatch.setenv(f"EAR_ADAPTER_{name}", "synthetic")
    monkeypatch.setenv("EAR_ADAPTER_DATA_ROOT", str(tmp_path))
    common = [
        "--module-state-dir",
        str(tmp_path),
        "--materials-root",
        str(inbox_root),
        "--source-id",
        SOURCE,
    ]
    with pytest.raises(SystemExit) as error:
        main(["material-deliver", *common])
    assert error.value.code == 2
    accept, deliver = (
        [cmd, *common, "--capture-id", CAPTURE] for cmd in ("material-accept", "material-deliver")
    )
    policy = tmp_path / "module-center-state.json"
    policy.write_text('{"version":2,"legacy_ear_enabled":false}')
    assert main(accept) == main(deliver) == 2
    remote.assert_not_called()
    source_factory.assert_not_called()
    assert not (inbox_root / "materials.sqlite3").exists()

    policy.write_text('{"version":2,"legacy_ear_enabled":true}')
    assert main(accept) == 0
    assert storage.count(Query("audio_ref")) == 0
    assert len(calls) == 3
    audio = tmp_path / AUDIO_FILE.path
    audio.parent.mkdir(parents=True)
    audio.write_bytes(AUDIO_BYTES)
    monkeypatch.delenv("EAR_ADAPTER_EAR_URL")
    monkeypatch.delenv("EAR_ADAPTER_EAR_TOKEN")
    assert main(deliver) == 0
    assert storage.count(Query("audio_ref")) == 1
    source_factory.assert_called_once()
    assert len(calls) == 3
    output = capsys.readouterr().out
    assert CAPTURE not in output
    assert [json.loads(line).get("state") for line in output.splitlines()] == [
        None,
        None,
        "accepted",
        "dispatched",
    ]


def test_storage_read_preflight_is_required(inbox_root, config):
    storage = Mock()
    storage.query.side_effect = PermissionDenied("private token")
    with pytest.raises(PermissionDenied, match="read_types"):
        LegacyMaterialHandoff(Inbox(inbox_root), SOURCE, storage, config)
    storage.get.assert_not_called()
    storage.write.assert_not_called()
