"""HTTP tests over a real private spool; Storage wire authentication is simulated."""

from __future__ import annotations

import asyncio
import errno
import gzip
import io
import json
import select
import sqlite3
import subprocess
import sys
import tempfile
import wave
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from ear_adapter import http_upload as recording_upload
from ear_adapter.recording_intake import SPLIT_SETTINGS_KEY, IntakeStorageError, RecordingIntake
from ear_api.app import create_app
from ear_api.module_center import ModuleCenter
from ear_api.upstream import Upstream
from ear_contracts import new_id
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.types import Message, Scope

from .conftest import ADMIN, STORAGE_USER, USER, headers, settings
from .test_account_module_controls import DEVICES, RECORDING, control, mutator
from .test_account_module_controls import lane as lane
from .test_multiuser import KEY_A

ROUTE = "/v1/recording-uploads"
PAGE = "/recording-upload/"
ORIGIN = "http://testserver"
TIME = "2026-11-20T18:01:02-07:00"
UPLOAD = {
    **headers(),
    "Origin": ORIGIN,
    "Content-Type": "audio/wav",
    "X-Recording-Started-At": TIME,
}
OWNER = {"subject": "owner", "role": "user", "token": USER, "storage_token": STORAGE_USER}
SECOND = {"subject": "other", "role": "user", "token": "b" * 43, "storage_token": "d" * 43}


def wav() -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as writer:
        writer.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0" * 128_000)
    return out.getvalue()


class Wire:
    def __init__(self) -> None:
        self.calls = 0
        self.revoke = False
        self.deny_at: int | None = None

    def reply(self, req: httpx.Request) -> httpx.Response:
        self.calls += 1
        assert req.url.path == "/v1/identity"
        assert req.headers["authorization"] == "Bearer " + STORAGE_USER
        if self.revoke or self.deny_at == self.calls:
            return httpx.Response(401)
        return httpx.Response(200, json={"codec": 1, "module": "api"})


def gateway(root: Path, **kwargs):
    config = settings(
        "http://upstream.invalid",
        **{"recording_intake_root": root, "recording_intake_owner": "owner", **kwargs},
    )
    wire = Wire()
    return create_app(config, upstream=Upstream(config, httpx.MockTransport(wire.reply))), wire


@pytest.fixture
def api(tmp_path: Path) -> Iterator[tuple[TestClient, Wire, Path]]:
    root = tmp_path / "recordings"
    app, wire = gateway(root)
    with TestClient(app) as client:
        yield client, wire, root


def test_raw_wav_durable_duplicate_conflict_and_worker_states(api):
    client, wire, root = api
    RecordingIntake(root).arm_new_uploads()
    data = wav()  # deliberately exceeds the ordinary JSON cap
    accepted = client.post(ROUTE, headers=UPLOAD, content=data)
    assert accepted.status_code == 202
    job = accepted.json()
    assert job == {"id": job["id"], "state": "queued", "duplicate": False}
    assert wire.calls == 2
    status_url = ROUTE + "/" + job["id"]
    status = client.get(status_url, headers=headers())
    assert status.headers["cache-control"] == "no-store"
    assert status.json() == {"id": job["id"], "state": "queued", "attempts": 0, "error": None}
    again = client.post(
        ROUTE,
        headers={**UPLOAD, "X-Recording-Started-At": "2026-11-21T01:01:02Z"},
        content=iter((data[:25000], data[25000:])),
    )
    assert again.status_code == 200
    assert again.json() == {**job, "duplicate": True}
    conflict = client.post(
        ROUTE, headers={**UPLOAD, "X-Recording-Started-At": "2026-11-21T01:01:03Z"}, content=data
    )
    assert conflict.status_code == 409
    assert conflict.json() == {"code": "recording_conflict"}
    assert len(list((root / "blobs").iterdir())) == 1
    with RecordingIntake(root).worker() as worker:
        claim = worker.claim()
        assert claim and claim.started_at == "2026-11-21T01:01:02Z"
        assert claim.ended_at is None
        assert claim.id == job["id"] and claim.attempt == 1
        with worker.open_audio(claim) as audio:
            assert audio.read() == data
        assert client.get(status_url, headers=headers()).json()["state"] == "processing"
        worker.save_result(claim, {"private_path": str(root)})
        worker.begin_commit(claim)
        assert client.get(status_url, headers=headers()).json()["state"] == "committing"
        worker.finish(claim, state="blocked")
    result = client.get(status_url, headers=headers()).json()
    assert result == {"id": job["id"], "state": "blocked", "attempts": 1, "error": "commit_unknown"}
    assert client.get(ROUTE + "/" + new_id(), headers=headers()).status_code == 404


def test_upload_stages_on_private_spool_without_system_tmp(api, monkeypatch):
    client, wire, root = api
    monkeypatch.setattr(tempfile, "tempdir", str(root / "missing-system-temp"))
    original = set(root.iterdir())
    assert client.post(ROUTE, headers=UPLOAD, content=wav()).status_code == 202
    wire.deny_at = wire.calls + 2  # Reject after staging, before committing.
    assert client.post(ROUTE, headers=UPLOAD, content=wav()).status_code == 401
    assert set(root.iterdir()) == original
    assert len(list((root / "blobs").iterdir())) == 1


def test_compatible_m4a_and_invalid_container(api):
    client, _, root = api
    RecordingIntake(root).arm_new_uploads()
    m4a = b"\0\0\0\x10ftypM4A \0\0\0\0\0\0\0\x08mdat"
    accepted = client.post(ROUTE, headers={**UPLOAD, "Content-Type": "audio/x-m4a"}, content=m4a)
    assert accepted.status_code == 202
    with RecordingIntake(root).worker() as worker:
        claim = worker.claim()
        assert claim and claim.media_type == "audio/mp4"
    bad = client.post(ROUTE, headers=UPLOAD, content=m4a)
    assert bad.status_code == 422 and bad.json() == {"code": "invalid_recording"}
    assert len(list((root / "blobs").iterdir())) == 1


def test_only_configured_owner_can_access_shared_audio_status(tmp_path):
    app, wire = gateway(tmp_path / "spool", bindings=[OWNER, SECOND])
    intake = RecordingIntake(tmp_path / "spool")
    phone = intake.accept(
        io.BytesIO(wav()),
        source="phone",
        collection_channel_id="phone:test",
        source_id="phone-1",
        started_at=TIME,
        media_type="audio/wav",
    )
    context = intake.accept(
        io.BytesIO(gzip.compress(b"{}\n")),
        source="phone",
        collection_channel_id="phone:test",
        source_id="context-1",
        started_at=TIME,
        media_type="application/gzip",
        kind="context",
    )
    with TestClient(app) as client:
        status = ROUTE + "/" + phone.id
        other = {"Authorization": "Bearer " + SECOND["token"]}
        for auth, expected in (({}, 401), (other, 403), ({"Cookie": "token=" + USER}, 401)):
            assert client.get(status, headers=auth).status_code == expected
            assert client.get(ROUTE, headers=auth).status_code == expected
            post_headers = {k: v for k, v in UPLOAD.items() if k != "Authorization"} | auth
            assert client.post(ROUTE, headers=post_headers, content=wav()).status_code == expected
        assert wire.calls == 0
        assert client.get(status, headers=headers()).status_code == 200
        assert client.get(ROUTE + "/" + context.id, headers=headers()).status_code == 404
        wire.revoke = True
        assert client.get(status, headers=headers()).status_code == 401
        assert client.get(ROUTE, headers=headers()).status_code == 401
        assert client.post(ROUTE, headers=UPLOAD, content=wav()).status_code == 401


def test_post_upload_reverification_prevents_publication_after_revocation(api):
    client, wire, root = api
    wire.deny_at = 2
    assert client.post(ROUTE, headers=UPLOAD, content=wav()).status_code == 401
    assert not list((root / "blobs").iterdir())


def test_owner_config_validation_and_protected_path(tmp_path):
    root = tmp_path / "spool"
    url = "http://upstream.invalid"
    base = {"recording_intake_root": root}
    owner = settings(url, **base, bindings=[OWNER]).recording_owner
    assert owner is not None and owner.subject == "owner"
    for overrides in (
        {},
        {"recording_intake_owner": "admin"},
        {"recording_intake_owner": "missing"},
        {"bindings": [OWNER, SECOND]},
        {"bindings": [OWNER], "public_origin": None},
        {"bindings": [OWNER], "recording_intake_root": Path("relative")},
        {"bindings": [OWNER], "static_dir": tmp_path},
        {"bindings": [OWNER], "recording_upload_timeout": 0},
        {"bindings": [OWNER], "recording_upload_max_bytes": (512 << 20) + 1},
        {"recording_intake_root": None, "recording_intake_owner": "owner"},
    ):
        with pytest.raises(ValidationError):
            settings(url, **(base | overrides))
    root.mkdir()
    root.chmod(0o755)  # Explicitly construct the unsafe fixture even under umask 077.
    with pytest.raises(IntakeStorageError):
        create_app(settings(url, **base, bindings=[OWNER]))


def test_trial_capacity_config_is_strict_and_opt_in(tmp_path):
    url = "http://upstream.invalid"
    key = "recording_upload_trial_capacity"
    assert settings(url).recording_upload_trial_capacity is None
    with pytest.raises(ValidationError, match="requires recording_intake_root"):
        settings(url, **{key: {}})
    base = {"recording_intake_root": tmp_path / "recordings", "bindings": [OWNER]}
    trial = settings(url, **base, **{key: {}}).recording_upload_trial_capacity
    assert trial is not None
    assert trial.model_dump() == {
        "min_free_bytes": 4 << 30,
        "max_blob_bytes": 256 << 20,
        "max_blob_entries": 256,
    }
    custom = {"min_free_bytes": 1, "max_blob_bytes": 2, "max_blob_entries": 3}
    trial = settings(url, **base, **{key: custom}).recording_upload_trial_capacity
    assert trial is not None and trial.model_dump() == custom
    for invalid in (
        False,
        {"min_free_bytes": 0},
        {"min_free_bytes": 4.5},
        {"max_blob_bytes": "256"},
        {"max_blob_bytes": True},
        {"max_blob_entries": 4097},
        {"max_blob_entries": 0},
        {"typo": 1},
    ):
        with pytest.raises(ValidationError):
            settings(url, **base, **{key: invalid})


def test_test_no_auth_keeps_fixed_user_binding_and_loopback_guards(tmp_path):
    loopback = "http://127.0.0.1:8086"
    app, wire = gateway(
        tmp_path / "spool", public_origin=loopback, test_no_auth=True, test_no_auth_role="admin"
    )
    with TestClient(app, base_url=loopback) as client:
        h = {k: v for k, v in UPLOAD.items() if k != "Authorization"} | {"Origin": loopback}
        assert client.get("/v1/session").json() == {"test_no_auth": True, "recording_upload": True}
        assert (
            client.post(ROUTE, headers={**h, "Host": "evil.invalid"}, content=wav()).status_code
            == 403
        )
        assert (
            client.post(
                ROUTE, headers={**h, "Sec-Fetch-Site": "same-site"}, content=wav()
            ).status_code
            == 403
        )
        accepted = client.post(ROUTE, headers=h, content=wav())
        assert accepted.status_code == 202 and wire.calls == 2
        status = ROUTE + "/" + accepted.json()["id"]
        # Caller cannot override the configured business binding, even with an admin token.
        assert client.get(status, headers={"Authorization": "Bearer " + ADMIN}).status_code == 200
        assert client.get(status, headers={"Origin": "null"}).status_code == 403


def test_page_assets_opt_in_and_ordinary_json_limit(api):
    client, _, _ = api
    assert client.get("/v1/session").json() == {"test_no_auth": False, "recording_upload": True}
    page = client.get(PAGE)
    assert page.status_code == 200
    assert 'type="datetime-local"' in page.text and 'id="offset"' in page.text
    assert 'type="file"' in page.text and 'id="job-id"' in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get(PAGE + "recording-upload.js").status_code == 200
    assert client.get(PAGE + "recording-upload.css").status_code == 200
    assert client.get(PAGE + "app.js").status_code == 404
    assert client.get("/plugins/recording-upload.js").status_code == 404
    app_assets = ("module-ui.js", "recording.js", "recording-view.css")
    for asset in app_assets:
        standalone = client.get(PAGE + asset)
        assert standalone.status_code == 200
        results_path = (
            "/results/module-ui.js"
            if asset == "module-ui.js"
            else f"/results/module-assets/recording_upload/{asset}"
        )
        hosted = client.get(results_path)
        assert hosted.status_code == 200 and standalone.content == hosted.content
        head = client.head(PAGE + asset)
        assert head.status_code == 200 and not head.content
        assert head.headers["content-length"] == standalone.headers["content-length"]
        assert client.post(PAGE + asset).status_code == 405
    for private in ("location-view.js", "recording-view.js", "manifest.json"):
        assert client.get(PAGE + private).status_code == 404
    assert 'src="/results/results-modules.js"' in client.get("/results/").text
    reply = client.post("/v1/feedback", headers=headers(), json={"large": "a" * 65536})
    assert reply.status_code == 413 and reply.json() == {"code": "body_too_large"}
    with TestClient(create_app(settings("http://upstream.invalid"))) as disabled:
        assert disabled.get("/v1/session").json() == {"test_no_auth": False}
        assert disabled.get(PAGE).status_code == 404
        assert disabled.post(ROUTE, headers=UPLOAD, content=b"audio").status_code == 404
        assert disabled.get(ROUTE, headers=headers()).status_code == 404
        assert disabled.get(ROUTE + "/" + new_id(), headers=headers()).status_code == 404


async def send_upload(
    app: FastAPI,
    request_headers: list[tuple[str, str]],
    messages: list[Message],
    *,
    delay: float = 0,
    query: bytes = b"",
    root_path: str = "",
    before_receive: Callable[[], Awaitable[None]] | None = None,
):
    reads = 0
    sent: list[Message] = []
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "http",
        "method": "POST",
        "path": root_path + ROUTE,
        "root_path": root_path,
        "query_string": query,
        "server": ("testserver", 80),
        "client": ("testclient", 1234),
        "headers": [(k.lower().encode(), v.encode()) for k, v in request_headers],
    }

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        assert messages, "upload read before validation or beyond end of stream"
        if before_receive is not None:
            await before_receive()
        if delay:
            await asyncio.sleep(delay)
        return messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    return sent[0]["status"], json.loads(sent[1]["body"]), reads


@pytest.mark.parametrize(
    ("header", "values", "query", "status", "code"),
    [
        ("X-Recording-Started-At", [], b"", 422, "recording_start_required"),
        ("X-Recording-Started-At", [""], b"", 422, "recording_start_required"),
        ("X-Recording-Started-At", [TIME, TIME], b"", 422, "invalid_recording_start"),
        ("X-Recording-Started-At", [TIME[:-6]], b"", 422, "invalid_recording_start"),
        ("X-Recording-Started-At", [TIME[:-6] + "-00:00"], b"", 422, "invalid_recording_start"),
        ("X-Recording-Started-At", ["2026-02-31T18:00:00Z"], b"", 422, "invalid_recording_start"),
        ("Content-Type", ["application/json"], b"", 415, "recording_media_required"),
        ("Content-Encoding", ["gzip"], b"", 415, "encoding_not_supported"),
        ("Content-Length", ["2048"], b"", 413, "recording_too_large"),
        ("Content-Length", ["1", "3"], b"", 422, "invalid_input"),
        ("Transfer-Encoding", ["gzip"], b"", 422, "invalid_input"),
        ("Origin", [], b"", 403, "origin_required"),
        ("Origin", ["http://elsewhere.invalid"], b"", 403, "cross_origin_denied"),
        ("Origin", [ORIGIN, ORIGIN], b"", 403, "cross_origin_denied"),
        ("Sec-Fetch-Site", ["same-site"], b"", 403, "cross_origin_denied"),
        ("Host", ["elsewhere.invalid"], b"", 403, "host_denied"),
        ("Authorization", [], b"", 401, "unauthenticated"),
        ("Authorization", ["Bearer " + ADMIN], b"", 403, "recording_owner_required"),
        ("Authorization", ["Bearer " + USER] * 2, b"", 401, "unauthenticated"),
        ("Content-Type", ["audio/wav"], b"path=private.wav", 422, "invalid_input"),
        ("Content-Type", ["audio/wav"], b"token=secret", 422, "invalid_input"),
    ],
)
def test_preflight_rejects_without_receive(tmp_path, header, values, query, status, code):
    root = tmp_path / "spool"
    app, wire = gateway(root, recording_upload_max_bytes=1024)
    baseline = {"Host": "testserver", **UPLOAD}
    baseline.pop(header, None)
    h = [*baseline.items(), *((header, v) for v in values)]
    assert asyncio.run(send_upload(app, h, [], query=query)) == (status, {"code": code}, 0)
    assert wire.calls == 0
    assert not list((root / "blobs").iterdir())


@pytest.mark.parametrize(
    ("extra", "messages", "delay", "expected"),
    [
        (
            {"Transfer-Encoding": "chunked"},
            [
                {"type": "http.request", "body": b"a" * 800, "more_body": True},
                {"type": "http.request", "body": b"b" * 225, "more_body": False},
            ],
            0,
            (413, "recording_too_large", 2),
        ),
        (
            {"Content-Length": "50"},
            [{"type": "http.request", "body": b"a" * 40}],
            0,
            (422, "invalid_input", 1),
        ),
        (
            {"Content-Length": "40"},
            [{"type": "http.request", "body": b"a" * 41}],
            0,
            (422, "invalid_input", 1),
        ),
        ({}, [{"type": "http.request"}], 0, (422, "invalid_recording", 1)),
        ({}, [{"type": "http.disconnect"}], 0, (400, "recording_upload_incomplete", 1)),
        (
            {},
            [{"type": "http.request", "body": b"a", "more_body": True}],
            0.1,
            (408, "recording_upload_timeout", 1),
        ),
    ],
)
def test_stream_limits_and_no_partial_acceptance(tmp_path, extra, messages, delay, expected):
    root = tmp_path / "spool"
    app, wire = gateway(root, recording_upload_max_bytes=1024, recording_upload_timeout=0.05)
    h = list({"Host": "testserver", **UPLOAD, **extra}.items())
    status, code, reads = expected
    assert asyncio.run(send_upload(app, h, messages.copy(), delay=delay)) == (
        status,
        {"code": code},
        reads,
    )
    assert wire.calls == 1
    assert not list((root / "blobs").iterdir())


def test_root_path_does_not_bypass_origin_or_upload_admission(tmp_path):
    root = tmp_path / "spool"
    app, wire = gateway(root)
    h = [(k, v) for k, v in {"Host": "testserver", **UPLOAD}.items() if k != "Origin"]
    assert asyncio.run(send_upload(app, h, [], root_path="/prefix")) == (
        403,
        {"code": "origin_required"},
        0,
    )
    body = wav()
    messages: list[Message] = [{"type": "http.request", "body": body}]
    status, receipt, reads = asyncio.run(
        send_upload(app, [*h, ("Origin", ORIGIN)], messages, root_path="/prefix")
    )
    assert (status, receipt["state"], reads, wire.calls) == (202, "queued", 1, 2)


def test_unprocessed_recording_has_no_result_and_owner_boundary_applies(api):
    client, wire, root = api
    intake = RecordingIntake(root)
    posted = client.post(ROUTE, headers=UPLOAD, content=wav())
    assert posted.status_code == 202
    job_id = posted.json()["id"]
    route = ROUTE + "/" + job_id + "/result"
    assert client.get(route).status_code == 401
    assert client.get(route, headers=headers(admin=True)).status_code == 403
    assert (
        client.get(route, headers=headers() | {"Origin": "https://elsewhere.invalid"}).status_code
        == 403
    )
    assert client.get(route, headers=headers()).status_code == 404
    assert client.get(route + "?part=location", headers=headers()).status_code == 422
    assert client.get(route + "?cursor=unused", headers=headers()).status_code == 422
    assert wire.calls == 3
    assert intake.published_audio_ref_id(job_id) is None


def test_audio_list_bounded_owner_projection_and_receive_only(api):
    client, wire, root = api
    intake = RecordingIntake(root)
    ids = [
        intake.accept(
            io.BytesIO(wav() + bytes([i])),
            source="web",
            collection_channel_id="web:test",
            source_id=None,
            started_at=TIME,
            media_type="audio/wav",
        ).id
        for i in range(27)
    ]
    intake.accept(
        io.BytesIO(gzip.compress(b"{}\n")),
        source="phone",
        collection_channel_id="phone:test",
        source_id="context-private",
        started_at=TIME,
        media_type="application/gzip",
        kind="context",
    )
    for h in ({"Host": "elsewhere.invalid"}, {"Origin": "null"}, {"Sec-Fetch-Site": "same-site"}):
        assert client.get(ROUTE, headers=headers() | h).status_code == 403
    assert client.get(ROUTE + "?limit=25", headers=headers()).status_code == 422
    assert client.request("GET", ROUTE, headers=headers(), content=b"{}").status_code == 422
    assert wire.calls == 0
    expected = {
        "items": [
            {"id": id, "state": "queued", "attempts": 0, "error": None}
            for id in reversed(ids[-25:])
        ],
        "enabled": True,
        "processing": False,
    }
    response = client.get(ROUTE, headers=headers())
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == expected
    assert not (root / "worker.lock").exists()
    intake.arm_new_uploads()
    assert client.get(ROUTE, headers=headers()).json() == expected
    with intake.worker() as worker:
        assert worker.claim() is None  # the listing neither arms nor resumes earlier uploads
        assert client.get(ROUTE, headers=headers()).json() == expected


def test_declared_upload_without_spool_space_is_rejected_before_receive(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    app, wire = gateway(root)
    data = wav()
    monkeypatch.setattr(
        recording_upload.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=len(data), f_frsize=1)
    )
    h = list({"Host": "testserver", **UPLOAD, "Content-Length": str(len(data))}.items())
    assert asyncio.run(send_upload(app, h, [])) == (
        507,
        {"code": "recording_insufficient_storage"},
        0,
    )
    assert wire.calls == 1
    assert not list((root / "blobs").iterdir())
    assert not list(root.glob(".request-*"))


@pytest.mark.parametrize(
    ("free_delta", "retained_delta", "existing_entries"),
    [(0, 0, 255), (-1, 0, 255), (0, 1, 255), (0, 0, 256)],
    ids=["exact-fit", "free-space", "retained-bytes", "entries"],
)
def test_trial_capacity_checks_reserve_and_retained_blob_boundaries(
    tmp_path, monkeypatch, free_delta, retained_delta, existing_entries
):
    root = tmp_path / "spool"
    app, wire = gateway(root, recording_upload_trial_capacity={})
    data = wav()
    free = (4 << 30) + 2 * len(data) + free_delta
    monkeypatch.setattr(
        recording_upload.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=free, f_frsize=1)
    )
    blobs = root / "blobs"
    for n in range(existing_entries - 1):
        (blobs / f"orphan-{n}").touch()
    with (blobs / ".orphaned-staging-file").open("wb") as f:
        f.truncate((256 << 20) - len(data) + retained_delta)  # sparse, synthetic
    h = list({"Host": "testserver", **UPLOAD, "Content-Length": str(len(data))}.items())
    if free_delta or retained_delta or existing_entries == 256:
        assert asyncio.run(send_upload(app, h, [])) == (
            507,
            {"code": "recording_trial_storage_full"},
            0,
        )
        assert wire.calls == 1
        assert len(list(blobs.iterdir())) == existing_entries
    else:
        assert asyncio.run(send_upload(app, h, [{"type": "http.request", "body": data}]))[0] == 202
        assert wire.calls == 2
        assert len(list(blobs.iterdir())) == 256
    assert not list(root.glob(".request-*"))


def test_trial_capacity_uses_full_budget_for_unknown_length_even_with_no_blobs(
    tmp_path, monkeypatch
):
    root = tmp_path / "spool"
    app, wire = gateway(root, recording_upload_trial_capacity={})
    monkeypatch.setattr(
        recording_upload.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=8 << 30, f_frsize=1)
    )
    data = wav()
    h = list({"Host": "testserver", **UPLOAD}.items())
    # Both the undisclosed 512 MiB default limit and a declared request 1 byte over cap are denied.
    for headers_ in (h, [*h, ("Content-Length", str((256 << 20) + 1))]):
        assert asyncio.run(send_upload(app, headers_, [])) == (
            507,
            {"code": "recording_trial_storage_full"},
            0,
        )
    assert wire.calls == 2
    assert not list((root / "blobs").iterdir())
    app, wire = gateway(
        root, recording_upload_trial_capacity={}, recording_upload_max_bytes=len(data)
    )
    assert asyncio.run(send_upload(app, h, [{"type": "http.request", "body": data}]))[0] == 202
    assert wire.calls == 2


def test_ordinary_upload_is_not_subject_to_trial_limits(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    app, wire = gateway(root)
    data = wav()
    monkeypatch.setattr(
        recording_upload.os,
        "fstatvfs",
        lambda _fd: SimpleNamespace(f_bavail=2 * len(data), f_frsize=1),
    )
    blobs = root / "blobs"
    for n in range(256):
        (blobs / f"orphan-{n}").touch()
    with (blobs / "orphan-0").open("wb") as f:
        f.truncate(256 << 20)
    with TestClient(app) as client:
        assert client.post(ROUTE, headers=UPLOAD, content=data).status_code == 202
    assert wire.calls == 2


def test_trial_capacity_does_not_follow_blob_symlinks(tmp_path, monkeypatch):
    root = tmp_path / "spool"
    data = wav()
    app, _ = gateway(
        root,
        recording_upload_trial_capacity={"max_blob_bytes": len(data) + 64, "min_free_bytes": 1},
    )
    monkeypatch.setattr(
        recording_upload.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=1 << 20, f_frsize=1)
    )
    outside = tmp_path / "outside"
    with outside.open("wb") as f:
        f.truncate(2048)
    (root / "blobs" / "stale-link").symlink_to("../../outside")
    with TestClient(app) as client:
        assert client.post(ROUTE, headers=UPLOAD, content=data).status_code == 202


@pytest.mark.parametrize("trial", [None, {}], ids=["ordinary", "trial"])
@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (errno.ENOSPC, 507, "recording_insufficient_storage"),
        (errno.EDQUOT, 507, "recording_insufficient_storage"),
        (errno.EIO, 503, "recording_intake_unavailable"),
        (sqlite3.SQLITE_FULL, 507, "recording_insufficient_storage"),
    ],
)
def test_spool_write_errors_are_classified_without_publishing(
    tmp_path, monkeypatch, error, status, code, trial
):
    root = tmp_path / "spool"
    app, wire = gateway(root, recording_upload_trial_capacity=trial)
    monkeypatch.setattr(
        recording_upload.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=8 << 30, f_frsize=1)
    )

    async def failed_write(*_args):
        if error == sqlite3.SQLITE_FULL:
            exc = sqlite3.OperationalError("private spool location")
            exc.sqlite_errorcode = error
            raise exc
        raise OSError(error, "private spool location")

    # stage_upload sanitizes exceptions from inside its context manager.
    monkeypatch.setattr(recording_upload, "stage_body", failed_write)
    with TestClient(app) as client:
        response = client.post(ROUTE, headers=UPLOAD, content=wav())
    assert response.status_code == status and response.json() == {"code": code}
    assert wire.calls == 1
    assert not list((root / "blobs").iterdir())
    assert not list(root.glob(".request-*"))


@pytest.mark.parametrize("trial", [None, {}], ids=["ordinary", "trial"])
def test_busy_and_disabled_uploads_do_not_read_body(tmp_path, monkeypatch, trial):
    root = tmp_path / "spool"
    origin = "http://127.0.0.1:8086"
    app, wire = gateway(
        root,
        public_origin=origin,
        test_no_auth=True,
        test_no_auth_role="admin",
        module_center_directory=tmp_path / "center",
        recording_upload_trial_capacity=trial,
        recording_upload_max_bytes=len(wav()),
    )
    monkeypatch.setattr(
        recording_upload.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=8 << 30, f_frsize=1)
    )
    enabled = True
    monkeypatch.setattr(ModuleCenter, "policy_enabled", lambda _center, _module: enabled)
    h = list({"Host": "127.0.0.1:8086", **UPLOAD, "Origin": origin}.items())

    async def scenario():
        nonlocal enabled
        receiving = asyncio.Event()
        release = asyncio.Event()

        async def wait_for_release():
            receiving.set()
            await release.wait()

        messages: list[Message] = [{"type": "http.request", "body": wav()}]
        async with asyncio.TaskGroup() as tasks:
            first = tasks.create_task(
                send_upload(app, h, messages, before_receive=wait_for_release)
            )
            await asyncio.wait_for(receiving.wait(), timeout=2)
            assert await send_upload(app, h, []) == (429, {"code": "recording_upload_busy"}, 0)
            assert wire.calls == 1
            enabled = False
            disabled = {"code": "recording_upload_disabled"}
            assert await send_upload(app, h, []) == (503, disabled, 0)
            release.set()
        assert first.result() == (503, disabled, 1)

    asyncio.run(scenario())
    assert wire.calls == 2
    assert not list((root / "blobs").iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux recording worker")
def test_live_readiness_and_crash_never_inferred_from_stale_marker(api):
    client, _, root = api
    intake = RecordingIntake(root)
    intake.arm_new_uploads()
    accepted = client.post(ROUTE, headers=UPLOAD, content=wav()).json()
    child = """
import signal
import sys
from pathlib import Path
from ear_adapter.recording_intake import RecordingIntake

with RecordingIntake(Path(sys.argv[1])).worker() as worker, worker.advertise_ready():
    print('ready', flush=True)
    signal.pause()
"""

    def snapshot():
        return client.get(ROUTE, headers=headers()).json()

    before = snapshot()
    assert before == {
        "enabled": True,
        "processing": False,
        "items": [{"id": accepted["id"], "state": "queued", "attempts": 0, "error": None}],
    }
    with subprocess.Popen(
        [sys.executable, "-c", child, str(root)], stdout=subprocess.PIPE, text=True
    ) as worker:
        try:
            assert worker.stdout is not None
            assert select.select([worker.stdout], [], [], 5)[0]
            assert worker.stdout.readline() == "ready\n"
            assert snapshot() == {**before, "processing": True}
            assert client.get(ROUTE).status_code == 401
            assert client.get(ROUTE, headers=headers(admin=True)).status_code == 403
        finally:
            worker.kill()
            worker.wait(timeout=5)
    marker = root / "worker.ready"
    assert marker.is_file() and snapshot() == before
    with intake.worker():  # Having the singleton lock is not enough, even with a stale file.
        assert snapshot() == before
    marker.unlink()
    marker.symlink_to(root / "worker.lock")
    with intake.worker():
        assert snapshot() == before


def test_stage_settings_frozen_after_web_staging_not_before(lane, tmp_path, monkeypatch):
    web, *_ = lane
    intake = RecordingIntake(tmp_path / "spool-a", create=False)
    intake.arm_new_uploads()
    with intake.worker() as worker:
        worker.enable_split_processors(recover=True)
    assert control(web, KEY_A, RECORDING, True).status_code == 200
    original = recording_upload.stage_body

    async def stage(*args):
        await original(*args)
        # Simulate an operator disabling one stage while bytes were in flight.
        values = DEVICES | {"ambient_enabled": False, "speech_auto_process": False}
        change = await asyncio.to_thread(control, web, ADMIN, RECORDING, True, values=values)
        assert change.status_code == 200

    monkeypatch.setattr(recording_upload, "stage_body", stage)
    upload = mutator(KEY_A) | {"Content-Type": "audio/wav", "X-Recording-Started-At": TIME}
    accepted = web.post(ROUTE, headers=upload, content=wav())
    assert accepted.status_code == 202
    job_id = accepted.json()["id"]
    monkeypatch.setattr(recording_upload, "stage_body", original)
    assert control(web, ADMIN, RECORDING, True, 2, values=DEVICES).status_code == 200
    assert web.post(ROUTE, headers=upload, content=wav()).json()["duplicate"]
    with intake.worker() as worker:
        worker.enable_split_processors(recover=True)
        assert worker.run_one(lambda *_: {SPLIT_SETTINGS_KEY: {}})
    status = intake.get(job_id)
    assert status and status["processors"] == [
        {"phase": "speech", "state": "queued", "attempts": 0, "error": None}
    ]
