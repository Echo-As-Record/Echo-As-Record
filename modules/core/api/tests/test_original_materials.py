"""Synthetic device originals through authenticated production account routing."""

import hashlib
from io import BytesIO

import pytest
from ear_api import multiuser
from ear_contracts.source_material import Material
from ear_materials import Inbox, Policy, Route
from ear_materials.originals import CHUNK_SIZE, OriginalScope
from fastapi.testclient import TestClient

from .test_device_http import Exchange
from .test_dynamic_accounts import C, D
from .test_dynamic_accounts import terminals as terminals
from .test_external_https_origin import PUBLIC, enable_external
from .test_managed_only_multiuser import fresh_env as fresh_env
from .test_multiuser import ORIGIN, auth

ROOT = "/v1/materials"
DATA = b"synthetic" * 16000
SOURCE = "phone:synthetic"


@pytest.mark.parametrize("external", [False, True])
def test_original_lifecycle(fresh_env, terminals, tmp_path, external):
    origin = PUBLIC if external else ORIGIN
    if external:
        enable_external(fresh_env)
    one, two = (fresh_env.enroll(key, ready=True) for key in (C, D))
    for key in (C, D):
        fresh_env.publish(key, fresh_env.descriptor(key))
    (tmp_path / "synthetic-inbox").mkdir(mode=0o700)
    inbox = Inbox(tmp_path / "synthetic-inbox")
    material = Material(
        kind="recording_audio",
        version=1,
        material_id="client-id",
        captured_at="2026-01-01T00:00:00Z",
        media_type="audio/mp4",
    )
    policy = Policy(
        [
            Route(
                source=SOURCE,
                kind=material.kind,
                versions=(1,),
                target="speech",
                max_bytes=len(DATA),
            )
        ]
    )
    receipt = inbox.accept(SOURCE, material, BytesIO(DATA), policy)
    item = ROOT + "/" + receipt.id
    content = item + "/content"
    calls = []

    class Originals(Exchange):
        async def originals(self, account, request):
            calls.append((account, request))
            return inbox.originals(request, sources={SOURCE} if account == C else set())

    exchange = Originals()
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    app = (
        multiuser.create_multiuser_app(settings, device_exchange=exchange)
        if external
        else multiuser.create_multiuser_app(settings, original_port=exchange.originals)
    )
    h = auth(one)
    write = h | {"Origin": origin}
    with TestClient(app, base_url=origin) as web:
        assert web.get(ROOT).status_code == 401
        assert web.get(content).status_code == 401
        assert web.delete(item, headers=h).status_code == 403
        assert web.delete(item, headers=h | {"Origin": "https://other.test"}).status_code == 403
        assert web.delete(item + "?account=other", headers=write).status_code == 422
        assert web.delete(item + "/content", headers=write).status_code == 404
        if external:
            assert web.get(ORIGIN + ROOT, headers=h).status_code == 404
        for query in (
            "account=other",
            "before=1",
            "source=a&source=b",
            "limit=101",
            "limit=0",
            "kind=bad/type",
            "since=not-time",
            "since=2026-01-02T00:00:00Z&until=2026-01-01T00:00:00Z",
        ):
            assert web.get(ROOT + "?" + query, headers=h).status_code == 422
        assert calls == []
        assert web.get(ROOT, headers=auth(two)).json() == {"items": [], "next_before": None}
        for path in (item, content, item + "/processing", item + "/records"):
            assert web.get(path, headers=auth(two)).status_code == 404
        assert web.delete(item, headers=auth(two) | {"Origin": origin}).status_code == 404
        page = web.get(
            ROOT, params={"kind": "recording_audio", "source": SOURCE, "limit": 1}, headers=h
        ).json()
        detail = web.get(item, headers=h).json()
        assert page == {"items": [detail], "next_before": None}
        assert detail["id"] == receipt.id and detail["state"] == "accepted"
        assert "material_id" not in detail and "payload" not in detail
        assert (
            web.get(ROOT, params={"until": material.captured_at}, headers=h).json()["items"] == []
        )
        assert web.get(ROOT, params={"since": material.captured_at}, headers=h).json() == page
        assert web.get(item + "/processing", headers=h).json() == {
            "id": receipt.id,
            "state": "accepted",
            "job": None,
        }
        assert web.get(item + "/records", headers=h).status_code == 404
        assert web.delete(item, headers=write).status_code == 409
        assert inbox.deliver_once("speech", lambda *_: None) == "dispatched"
        assert web.get(item, headers=h).json()["state"] == "dispatched"
        head = web.head(content, headers=h)
        assert head.status_code == 200 and int(head.headers["content-length"]) == len(DATA)
        assert not any(req.op == "chunk" for _, req in calls)
        full = web.get(content, headers=h)
        assert full.content == DATA and full.headers["content-type"] == "audio/mp4"
        assert full.headers["cache-control"] == "no-store"
        assert full.headers["accept-ranges"] == "bytes"
        assert [req.length for _, req in calls if req.op == "chunk"] == [
            CHUNK_SIZE,
            CHUNK_SIZE,
            len(DATA) - 2 * CHUNK_SIZE,
        ]
        for span, start, stop in [
            ("65534-65539", 65534, 65540),
            ("-3", len(DATA) - 3, len(DATA)),
            ("10-", 10, len(DATA)),
            ("0-999999", 0, len(DATA)),
        ]:
            partial = web.get(content, headers=h | {"Range": "bytes=" + span})
            assert partial.status_code == 206 and partial.content == DATA[start:stop]
            assert partial.headers["content-range"] == f"bytes {start}-{stop - 1}/{len(DATA)}"
        for span in ("-0", "-", "1-0", "0-1,4-5", f"{len(DATA)}-"):
            invalid = web.get(content, headers=h | {"Range": "bytes=" + span})
            assert (
                invalid.status_code == 416
                and invalid.headers["content-range"] == f"bytes */{len(DATA)}"
            )
        for _ in range(2):
            assert web.delete(item, headers=write).status_code == 204
        assert inbox.accept(SOURCE, material, BytesIO(DATA), policy).duplicate
        assert web.get(content, headers=h).status_code == 404
        assert web.get(item, headers=h).status_code == 404
        assert web.get(ROOT, headers=h).json()["items"] == []


def test_generic_port_is_opt_in_and_does_not_serve_active_documents(fresh_env, terminals, tmp_path):
    user = fresh_env.enroll(C, ready=True)
    fresh_env.publish(C, fresh_env.descriptor(C))
    settings = multiuser.MultiuserSettings.model_validate(fresh_env.config)
    h = auth(user)
    with TestClient(multiuser.create_multiuser_app(settings), base_url=ORIGIN) as web:
        assert web.get(ROOT, headers=h).status_code == 404

    source = "synthetic:example"
    scope = OriginalScope(prefix="synthetic:", kinds=("document",))
    inbox = Inbox(tmp_path, original_scope=scope)
    doc = Material(
        kind="document",
        version=2,
        material_id="doc",
        captured_at="2026-02-01T10:00:00Z",
        media_type="text/html",
    )
    data = b"synthetic"
    receipt = inbox.store_original(
        source,
        doc,
        BytesIO(data),
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        max_bytes=100,
    )

    async def port(subject, request):
        assert subject == C
        if request.kind == "invalid":
            return {"items": [], "next_before": None, "private": "not for client"}
        return inbox.originals(request, sources={source})

    app = multiuser.create_multiuser_app(settings, original_port=port)
    with TestClient(app, base_url=ORIGIN) as web:
        assert web.get(ROOT + "?kind=recording_audio", headers=h).json()["items"] == []
        assert web.get(ROOT + "?kind=document", headers=h).json()["items"][0]["id"] == receipt.id
        response = web.get(f"{ROOT}/{receipt.id}/content", headers=h)
        assert response.content == data
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["x-content-type-options"] == "nosniff"
        failure = web.get(ROOT + "?kind=invalid", headers=h)
        assert failure.status_code == 503 and "private" not in failure.text


def test_desktop_receipt_to_storage_and_terminal_delete(fresh_env, terminals, tmp_path):
    from datetime import timedelta
    from pathlib import Path
    from unittest.mock import Mock

    from ear_adapter.config import AdapterConfig
    from ear_adapter.material_processing import enqueue_audio, reference_reader
    from ear_adapter.native_pipeline import NATIVE_ADAPTER_VERSION, ASRResult
    from ear_adapter.recording_intake import SPLIT_SETTINGS_KEY, RecordingIntake
    from ear_adapter.recording_worker import NativeRecordingPreparation, NativeRecordingPublication

    from .test_recording_upload import wav

    source = "desktop:desktop_" + "f" * 32
    owner, other = (fresh_env.enroll(key, ready=True) for key in (C, D))
    dto = fresh_env.descriptor(C)
    fresh_env.publish(C, dto)
    fresh_env.publish(D, fresh_env.descriptor(D))
    inbox = Inbox(tmp_path)
    data = wav()
    meta = Material(
        kind="recording_audio",
        version=1,
        material_id="clip",
        captured_at="2026-01-01T00:00:00Z",
        media_type="audio/wav",
    )
    route = Route(
        source=source, kind=meta.kind, versions=(1,), target="audio_both", max_bytes=len(data)
    )
    rid = inbox.accept(source, meta, BytesIO(data), Policy([route])).id
    intake = RecordingIntake(Path(dto["account"]["recording_intake_root"]))
    intake.arm_new_uploads()
    with intake.worker() as worker:
        worker.enable_split_processors(recover=True)

    def receive(job, stream):
        return enqueue_audio(
            intake, job, stream, processor_settings={"ambient_enabled": False}, reference=True
        )

    assert inbox.deliver_once("speech", receive, variants=("audio_both",)) == "dispatched"

    async def port(account, request):
        return inbox.originals(
            request, sources={source} if account == C else set(), finished=intake.material_finished
        )

    app = multiuser.create_multiuser_app(
        multiuser.MultiuserSettings.model_validate(fresh_env.config), original_port=port
    )
    path = ROOT + "/" + rid
    headers = auth(owner) | {"Origin": ORIGIN}
    with TestClient(app, base_url=ORIGIN) as web:
        assert web.get(path + "/processing", headers=auth(other)).status_code == 404
        assert web.get(path + "/processing", headers=headers).json()["job"]["state"] == "queued"
        assert web.delete(path, headers=headers).status_code == 409
        provider = Mock()
        provider.asr.return_value = ASRResult("complete")
        provider.ambient.return_value = ()
        native = NativeRecordingPreparation(
            provider,
            AdapterConfig(adapter_version=NATIVE_ADAPTER_VERSION),
            lambda *_: timedelta(seconds=1),
        )
        publisher = NativeRecordingPublication(terminals[2].storage.client("adapter"))

        def anchor(job, audio):
            return native(job, audio, phase="anchor") | {SPLIT_SETTINGS_KEY: {}}

        def phase_job(job, audio, phase, frozen):
            return native(job, audio, phase=phase)

        with (
            reference_reader(lambda *args: inbox.copy_reference("speech", *args)),
            intake.worker() as worker,
        ):
            assert worker.run_one(anchor, publisher)
            for _ in range(2):
                assert worker.run_processor(phase_job, publisher.publish_stage)
        status = web.get(path + "/processing", headers=headers).json()["job"]
        assert [(r["phase"], r["state"]) for r in status["processors"]] == [
            ("speech", "succeeded"),
            ("ambient", "succeeded"),
        ]
        result = web.get(path + "/records", headers=headers)
        assert result.status_code == 200, result.text
        assert web.get(path + "/records", headers=auth(other)).status_code == 404
        assert web.delete(path, headers=headers).status_code == 204
        assert web.get(path + "/records", headers=headers).status_code == 404
        assert (
            web.get("/v1/recording-uploads/" + status["id"] + "/result", headers=headers).json()
            == result.json()
        )
