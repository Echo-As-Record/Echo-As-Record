"""Synthetic corrections across the pure engine, closed wire, and authenticated PG paths."""

import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from ear_contracts import DEFAULT_REGISTRY, VersionRef, new_id
from ear_contracts.sequential import SequentialRecord
from ear_storage.auth import Principal
from ear_storage.http import create_app
from ear_storage.schema import connection
from ear_storage.service import _write_permissions
from ear_storage_client import (
    AppendRaw,
    Context,
    Create,
    DependencyInput,
    EditTranscriptText,
    InvalidRequest,
    MemoryStorage,
    PermissionDenied,
    Query,
    RegisterDependencies,
    Update,
)
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.testing import make_sequential
from ear_storage_client.wire import decode_request, encode_request
from fastapi.testclient import TestClient

from .test_auth import env as env
from .test_http import TestTransport

SYS = Context.system()
TYPE = "transcript_segment"
START = "2026-10-29T06:00:00Z"


def seed(storage, *, display="【说话人 S1】原文", truncated=False):
    row = make_sequential(
        TYPE,
        {"text": "原文", "audio_ref_id": new_id(), "text_truncated": truncated},
        start=START,
        display_text=display,
    )
    storage.client("adapter").write([AppendRaw(row)], SYS).check()
    return row


def exercise(storage, api):
    row = seed(storage)
    original = api.get(row.id)
    assert isinstance(original, SequentialRecord)
    rev = api.type_revision(TYPE)
    edit = EditTranscriptText(row.id, 1, " 合成纠错 ")
    with api.snapshot() as previous:
        reply = api.write([edit], SYS).check()
        assert not reply.events
        assert reply[0].outcome == "written" and reply[0].previous_version == 1
        assert reply[0].version == 2 and reply[0].id == row.id
        assert previous.get(row.id) == original and previous.get_version(row.id, 2) is None
    current = api.get(row.id)
    assert current == original.model_copy(
        update={
            "version": 2,
            "payload": {**original.payload, "text": edit.text},
            "display_text": "【说话人 S1】" + edit.text,
        }
    )
    assert api.get_version(row.id, 1) == original
    assert api.get_version(row.id, 2) == current
    assert api.get_many([row.id]) == {row.id: current}
    assert list(api.query(Query(TYPE)).items) == [current]
    assert api.count(Query(TYPE)) == 1
    unchanged = api.write([EditTranscriptText(row.id, 2, edit.text)], SYS).check()
    assert not unchanged.events and unchanged[0].outcome == "unchanged"
    assert api.type_revision(TYPE) == rev + 1
    conflict = api.write([edit], SYS).conflict
    assert (
        conflict
        and conflict.reason == "version_mismatch"
        and conflict.details == {"current_version": 2}
    )
    retry = (
        storage.client("adapter")
        .write([AppendRaw(row.model_copy(update={"id": new_id()}))], SYS)
        .check()
    )
    assert retry[0].outcome == "deduplicated" and retry[0].id == row.id and retry[0].version == 1
    assert not retry.events and api.get(row.id) == current
    failed = api.write(
        [EditTranscriptText(row.id, 2, "回滚"), EditTranscriptText(new_id(), 1, "缺失")], SYS
    )
    assert failed.conflict and failed.conflict.reason == "not_found"
    assert api.get(row.id) == current and api.get_version(row.id, 3) is None
    api.write([EditTranscriptText(row.id, n, str(n + 1)) for n in range(2, 11)], SYS).check()
    with api.snapshot() as reader:
        assert reader.get(row.id).version == 11
        assert reader.get_version(row.id, 2) == current
        assert reader.get_version(row.id, 10).display_text == "【说话人 S1】10"
    return row.id


def test_memory_edit_versions_dedup_and_atomicity():
    storage = MemoryStorage()
    api = storage.client("api")
    rid = exercise(storage, api)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(
            pool.map(lambda t: api.write([EditTranscriptText(rid, 11, t)], SYS), ("甲", "乙"))
        )
    assert sum(r.ok for r in replies) == 1
    assert [r.conflict.reason for r in replies if r.conflict] == ["version_mismatch"]
    assert len(storage.events) == 1


def test_no_other_mutation_paths_or_truncated_edits():
    storage = MemoryStorage()
    row = seed(storage, display="不匹配的旧展示")
    op = EditTranscriptText(row.id, 1, "修正")
    for module in ("adapter", "extraction", "recording_attribution", "api_user"):
        with pytest.raises(PermissionDenied):
            storage.client(module).write([op], SYS)
    api = storage.client("api")
    with pytest.raises(PermissionDenied):
        api.write([AppendRaw(row)], SYS)
    with pytest.raises(InvalidRequest):
        api.write([Update(TYPE, row.id, 1, {"text": "覆盖"})], SYS)
    truncated = seed(storage, truncated=True)
    with pytest.raises(InvalidRequest):
        api.write([EditTranscriptText(truncated.id, 1, "修正")], SYS)
    other = make_sequential("ambient_sound", start=START)
    storage.client("adapter").write([AppendRaw(other)], SYS).check()
    conflict = api.write([EditTranscriptText(other.id, 1, "拒绝")], SYS).conflict
    assert conflict and conflict.reason == "not_found"
    api.write([op], SYS).check()
    current = api.get(row.id)
    assert isinstance(current, SequentialRecord) and current.display_text == op.text


@pytest.mark.parametrize("text", ["", " \t\n", "\u3000", "a\x00b", "a" * 8193, "\ud800"])
def test_text_validation(text):
    with pytest.raises(InvalidRequest):
        EditTranscriptText(new_id(), 1, text)


@pytest.mark.parametrize("payload", [{}, {"text": None}, {"text": 123}])
def test_no_fabricated_text_in_legacy_record(payload):
    storage = MemoryStorage()
    row = make_sequential(TYPE, payload, start=START)
    storage.client("adapter").write([AppendRaw(row)], SYS).check()
    api = storage.client("api")
    with pytest.raises(InvalidRequest):
        api.write([EditTranscriptText(row.id, 1, "新增")], SYS)
    assert api.get_version(row.id, 2) is None
    assert len(storage.events) == 1


def test_closed_wire():
    op = EditTranscriptText(new_id(), 1, "字" * 8192)
    text = encode_request([op], SYS)
    assert decode_request(text) == ((op,), SYS)
    for extra in ({"module": "api"}, {"payload": {}}, {"expected_version": True}, {"text": " "}):
        data = json.loads(text)
        data["ops"][0]["body"].update(extra)
        with pytest.raises(InvalidRequest):
            decode_request(json.dumps(data))


def test_storage_permission_preflight_uses_identity_and_live_read_grant():
    reader = Mock()
    reader.record_types.return_value = {}
    ops = [EditTranscriptText(new_id(), 1, "合成文字")]
    for module, grants in (("api", []), ("adapter", [TYPE]), ("extraction", [TYPE])):
        principal = Principal(new_id(), module, frozenset(grants), frozenset())
        with pytest.raises(PermissionDenied):
            _write_permissions(principal, reader, DEFAULT_REGISTRY, ops, SYS)
    principal = Principal(new_id(), "api", frozenset({TYPE}), frozenset())
    assert _write_permissions(principal, reader, DEFAULT_REGISTRY, ops, SYS) == {TYPE}
    with pytest.raises(PermissionDenied):
        _write_permissions(
            principal, reader, DEFAULT_REGISTRY, [Update(TYPE, new_id(), 1, {})], SYS
        )


@pytest.mark.postgres
def test_authenticated_pg_transcript_edit(env):
    dsn, store, service, operator = env
    issued = operator.issue_principal("api", read_types=[TYPE])
    with (
        TestClient(create_app(service)) as http,
        RemoteStorageClient(issued.token, "http://test", transport=TestTransport(http)) as api,
    ):
        rid = exercise(store, api)
        request = new_id()
        edit = EditTranscriptText(rid, 11, "重新编辑")
        first = api.write([edit], SYS, request_id=request).check()
        assert api.write([edit], SYS, request_id=request) == first
        with connection(dsn) as conn:
            assert conn.execute("SELECT count(*) FROM storage.outbox").fetchone() == (1,)
        for module, grants in (("api", []), ("adapter", [TYPE])):
            denied = operator.issue_principal(module, read_types=grants)
            with pytest.raises(PermissionDenied):
                service.client(denied.token).write([edit], SYS)
        operator.set_grants(issued.principal_id, read_types=[])
        with pytest.raises(PermissionDenied):
            api.write([edit], SYS, request_id=request)
        assert api.get_version(rid, 1) is None
    # Field references to historical versions compare the original and current payload.
    extraction = store.client("extraction")
    aid = new_id()
    ref = VersionRef(data_type=TYPE, id=rid, version=1)
    extraction.write(
        [
            Create("activity", aid, {}),
            RegisterDependencies("activity", aid, [DependencyInput(ref, ("audio_ref_id",))]),
        ],
        SYS,
    ).check()
    stale = extraction.write(
        [RegisterDependencies("activity", aid, [DependencyInput(ref, ("text",))])], SYS
    )
    assert stale.conflict and stale.conflict.reason == "stale_dependency"
