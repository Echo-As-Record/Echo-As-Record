"""Authenticated gateway through the wire codec to synthetic account stores."""

import json
from pathlib import Path

import pytest
from ear_contracts import new_id
from ear_contracts.sequential import NewSequentialRecord
from ear_storage_client import AppendRaw, Context

from .conftest import ADMIN, headers
from .test_account_module_controls import lane as lane
from .test_account_module_controls import mutator
from .test_multiuser import KEY_A, KEY_B, auth


@pytest.fixture
def segment():
    example = (
        Path(__file__).resolve().parents[4]
        / "contracts/records/examples/sequential-record.transcript-segment.valid.json"
    )
    data = json.loads(example.read_text())
    del data["version"], data["ingested_at"]
    return NewSequentialRecord.model_validate(data)


def seed(store, row):
    store.storage.client("adapter").write([AppendRaw(row)], Context.system()).check()
    return f"/v1/records/transcript_segment/{row.id}"


def test_edit_and_read_versions_through_wire(gateway, segment):
    web, store, _ = gateway
    path = seed(store, segment)
    original = web.get(path, headers=headers()).json()
    edit = {"text": "合成修订\n第二行 <b>文字</b>", "expected_version": 1}
    reply = web.patch(path + "/text", headers=headers(), json=edit)
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"id": segment.id, "version": 2, "text": edit["text"]}
    assert reply.headers["cache-control"] == "no-store"
    stale = web.patch(path + "/text", headers=headers(), json=edit | {"text": "并发草稿"})
    assert stale.status_code == 409 and stale.json()["code"] == "version_mismatch"
    assert edit["text"] not in stale.text
    same = web.patch(path + "/text", headers=headers(), json=edit | {"expected_version": 2})
    assert same.json() == reply.json()
    current = web.get(path, headers=headers()).json()
    assert current == original | {
        "version": 2,
        "display_text": "【说话人 S1】" + edit["text"],
        "payload": original["payload"] | {"text": edit["text"]},
    }
    window = {
        "kind": "transcript_segment",
        "start": original["event_start"],
        "end": original["event_end"],
    }
    timeline = "/v1/apps/sequential_records/source-timeline"
    [row] = web.get(timeline, params=window | {"view": "records"}, headers=headers()).json()[
        "items"
    ]
    assert row["display_text"] == current["display_text"]
    [legacy] = web.get(timeline, params=window | {"source": "all"}, headers=headers()).json()[
        "items"
    ]
    assert legacy["text"] == edit["text"]
    assert web.get(path + "?version=1", headers=headers()).json() == original
    page = web.get(path + "/history?limit=1", headers=headers()).json()
    assert page == {"items": [original], "next_after_version": 1}
    assert web.get(path + "/history?after_version=1", headers=headers()).json() == {
        "items": [current],
        "next_after_version": None,
    }


def test_closed_edit_surface(gateway, segment):
    web, store, _ = gateway
    path = seed(store, segment) + "/text"
    valid = {"expected_version": 1, "text": "合成文字"}
    assert web.patch(path, json=valid).status_code == 401
    assert web.patch(path, headers=headers(True), json=valid).status_code == 403
    for change in (
        {"text": " \n"},
        {"text": 3},
        {"text": "x" * 8193},
        {"text": "x\0"},
        {"expected_version": True},
        {"expected_version": 0},
        {"expected_version": "1"},
        {"display_text": "x"},
        {"audio_ref_id": new_id()},
        {"payload": {}},
        {"local_speaker_id": new_id()},
        {"event_start": "2026-01-01T00:00:00Z"},
    ):
        assert web.patch(path, headers=headers(), json=valid | change).status_code == 422
    assert web.patch(path + "?version=1", headers=headers(), json=valid).status_code == 422
    assert not store.requests
    missing = path.replace(segment.id, new_id())
    assert web.patch(missing, headers=headers(), json=valid).status_code == 404
    assert (
        web.patch(
            path.replace("transcript_segment", "audio_ref"), headers=headers(), json=valid
        ).status_code
        == 404
    )
    assert store.client.get(segment.id).version == 1


def test_production_edit_is_personal_and_same_origin(lane, segment):
    web, owner, other, *_ = lane
    path = seed(owner, segment)
    change = {"expected_version": 1, "text": "仅第一户"}
    for h in (mutator(ADMIN), auth(KEY_A), mutator(KEY_A) | {"Origin": "https://other.invalid"}):
        assert web.patch(path + "/text", headers=h, json=change).status_code == 403
    assert not owner.requests and not other.requests
    assert web.patch(path + "/text", headers=mutator(KEY_B), json=change).status_code == 404
    assert not owner.requests
    assert web.patch(path + "/text", headers=mutator(KEY_A), json=change).status_code == 200
    assert web.get(path + "/history", headers=auth(KEY_B)).status_code == 404
    assert web.get(path, headers=auth(KEY_A)).json()["payload"]["text"] == change["text"]
