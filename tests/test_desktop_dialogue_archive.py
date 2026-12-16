"""Exercise the authenticated account reader with ordinary synthetic device archives."""

import gzip
import hashlib
import io
import json
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from ear_api.business import feedback_identity
from ear_contracts.source_material import Material
from ear_device_exchange.materials import account_inbox, device_inbox
from ear_device_exchange.registry import Device, Registry, material_source
from ear_materials import MaterialRejected, Policy, Route

from tools.desktop_dialogues import collect, dispatch, initial, parse_archive, plan, preflight

USER_START = "2026-01-05T15:42:00.031Z"
USER_TEXT = "周末一起去看房。"
USER = dict(
    type="ai_dialogue",
    version=1,
    source="codex",
    role="user",
    source_id="codex:" + "a" * 64,
    revision=1,
    kind="text",
    text=USER_TEXT,
    event_start=USER_START,
    event_end=USER_START,
)
REPLY = USER | dict(
    source="claude",
    source_id="claude:" + "b" * 64,
    role="assistant",
    kind="context",
    text="需要整理一份看房清单吗？",
    event_start="2026-01-05T15:54:00Z",
    event_end="2026-01-05T15:54:00Z",
)
ZONE = ZoneInfo("Asia/Shanghai")
UNTIL = datetime(2026, 1, 7, tzinfo=UTC)


def pack(*rows):
    return gzip.compress(b"".join(json.dumps(r).encode() + b"\n" for r in rows))


def account(root, subject="alpha"):
    for name in ("control", "materials", "state"):
        (root / name).mkdir(mode=0o700)
    path = root / "control/exchange.json"
    path.write_text(
        json.dumps(
            dict(
                state_dir="/state/data/devices/state",
                materials_root="/state/data/devices/materials",
                audio_target="speech",
                bind="127.0.0.1:0",
            )
        )
    )
    path.chmod(0o600)
    device = Device(
        uuid4().hex, hashlib.sha256(subject.encode()).hexdigest(), subject, "fixture", 1
    )
    Registry(root / "state").activate(device)
    writer = device_inbox(root / "materials", subject)
    reader = account_inbox(root, subject)
    assert reader and not account_inbox(root, "other")
    source = material_source(device.device_id)

    def archive(data, prefix="ai-"):
        digest = hashlib.sha256(data).hexdigest()
        material = Material(
            kind="recording_context",
            version=1,
            media_type="application/gzip",
            material_id=prefix + digest,
            captured_at=USER_START,
        )
        route = Route(
            source=source,
            kind=material.kind,
            versions=(1,),
            target="recording_context_archive",
            max_bytes=1 << 20,
        )
        return writer.archive_context(
            source, material, io.BytesIO(data), Policy([route]), size=len(data), sha256=digest
        )

    return reader, archive


@pytest.mark.parametrize(
    "edit",
    [
        {"role": "user"},
        {"source": "codex"},
        {"version": True},
        {"version": 2},
        {"revision": 2},
        {"source_id": "bad"},
        {"role": []},
        {"channel": "admin"},
        {"event_end": "2026-01-06T01:00:00Z"},
        {"text": " "},
    ],
)
def test_bad_tail_rejects_all(edit):
    with pytest.raises(ValueError):
        parse_archive(pack(USER, REPLY | edit))


def test_archive_and_incremental(tmp_path):
    inbox, put = account(tmp_path)
    put(pack(dict(type="gps")), prefix="gps-")
    put(pack(USER, REPLY, dict(type="gps")))
    put(pack(REPLY))
    put(pack(USER, REPLY | dict(role="user")))
    state = initial("alpha")
    result = collect(inbox, state, lambda: None, None)
    assert result["archives"] == 3 and not state["after"]

    def submit(item):
        return item.source_id

    result = collect(inbox, state, lambda: None, submit)
    assert result["collected"] == 2 and result["duplicates"] == 1
    assert result["invalid_archives"] == 1
    assert not collect(inbox, state, lambda: None, submit)
    plan(state, ZONE, datetime.fromisoformat(USER_START))
    assert not state["jobs"]
    plan(state, ZONE, UNTIL)
    assert len(state["jobs"]) == 1 and not state["waiting"]
    assert next(iter(state["jobs"].values()))["interval"] == dict(
        start="2026-01-05T15:42:00Z", end="2026-01-05T15:54:01Z"
    )
    assert USER_TEXT not in json.dumps(state, ensure_ascii=False)
    put(pack(USER))
    assert collect(inbox, state, lambda: None, submit)["duplicates"] == 1
    assert not state["waiting"]
    with pytest.raises(MaterialRejected):
        parse_archive(pack(USER)[:-3])


def test_midnight_isolation_and_context_only():
    state = initial("alpha")
    state["waiting"] = {
        "a": ["2026-01-05T15:58:00Z", "text"],
        "b": ["2026-01-05T16:01:00Z", "text"],
        "c": ["2026-01-05T17:40:00Z", "context"],
    }
    plan(state, ZONE, UNTIL)
    assert len(state["jobs"]) == 2
    assert not state["waiting"]


@pytest.mark.parametrize("has_match", [True, False])
def test_partial_restart_and_lost_response(tmp_path, has_match):
    inbox, put = account(tmp_path)
    put(pack(USER, REPLY))
    stored = {}

    def submit(item):
        stored.setdefault(item.source_id, uuid4().hex)
        if item.kind == "context":
            raise TimeoutError
        return stored[item.source_id]

    with pytest.raises(TimeoutError):
        collect(inbox, initial("alpha"), lambda: None, submit)
    state = initial("alpha")
    collect(inbox, state, lambda: None, lambda item: stored[item.source_id])
    assert len(state["seen"]) == 2
    plan(state, ZONE, UNTIL)
    (key,) = state["jobs"]
    fid, _ = feedback_identity("alpha", key)
    calls = []

    def respond(request):
        if request.method == "POST":
            calls.append(json.loads(request.content))
            if len(calls) == 1:
                raise httpx.ReadTimeout("lost")
            return httpx.Response(202, json={"feedback_id": fid})
        if request.url.path == "/v1/records/artifact":
            row = dict(
                id="artifact",
                writer="extraction",
                status="active",
                root_feedback_id=fid,
                payload=dict(body_md="note", source_evidence_ids=[stored[USER["source_id"]]]),
            )
            if "cursor" not in request.url.params:
                return httpx.Response(
                    200,
                    json=dict(items=[row | dict(root_feedback_id="unrelated")], next_cursor="next"),
                )
            return httpx.Response(
                200, json=dict(items=[row] if has_match else [], next_cursor=None)
            )
        return httpx.Response(200, json={"feedback_id": fid, "status": "succeeded"})

    with httpx.Client(base_url="https://test", transport=httpx.MockTransport(respond)) as api:
        with pytest.raises(httpx.ReadTimeout):
            dispatch(api, state, lambda: None)
        result = dispatch(api, state, lambda: None)
        assert result["visible_notes"] == int(has_match)
        assert result["no_visible_note"] == int(not has_match)
        assert not dispatch(api, state, lambda: None)["succeeded"]
    assert len(calls) == 2 and calls[0] == calls[1]


def test_wrong_subject():
    with (
        httpx.Client(
            base_url="https://test",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"subject": "beta", "role": "user"})
            ),
        ) as api,
        pytest.raises(PermissionError),
    ):
        preflight(api, "alpha")


def test_authorized_cli_dry_run(tmp_path, monkeypatch, capsys):
    from ear_api.account_directory import AccountDirectory
    from ear_api.directory_primitives import GatewayError

    from tools.desktop_dialogues import main

    (tmp_path / "identity").mkdir(mode=0o700)
    devices = tmp_path / "devices"
    devices.mkdir(mode=0o700)
    auth = AccountDirectory(tmp_path / "identity/accounts.json")
    admin = auth.bootstrap(subject="owner")
    owner = auth.create(admin.credential, subject="alpha")
    _, put = account(devices)
    put(pack(USER, REPLY))
    monkeypatch.setattr("sys.argv", ["worker", "--subject", "alpha", "--data", str(tmp_path)])
    with pytest.raises(GatewayError, match="account_unavailable"):
        main()
    auth.request_initialization(owner.credential)
    assert auth.finish_initialization("alpha", ready=True)
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {"archives": 1, "codex": 1, "claude": 1}
