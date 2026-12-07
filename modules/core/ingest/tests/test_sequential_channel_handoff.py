"""Real paired material HTTP boundary -> private inbox -> post-cutover recording jobs."""

import io
import json
import wave
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from ear_adapter.material_processing import dispatch
from ear_adapter.recording_intake import RecordingIntake
from ear_ingest.app import create_app
from ear_ingest.material_http import PATH
from ear_ingest.pairing import Pairing
from ear_materials import Inbox
from ear_sequential_records.source_timeline import page, window
from ear_storage_client import MemoryStorage, Query
from fastapi.testclient import TestClient
from geo_adapter.material_processing import publish_gps


class SyntheticRecognition:
    """Fixed recognizer result; no external model, process or microphone."""

    def asr(self, audio, capture):
        from ear_adapter.ear_api import AudioChunk, SpeechSegment
        from ear_adapter.native_pipeline import ASRResult

        span = {"started_at": capture.started_at, "ended_at": capture.ended_at}
        chunk = AudioChunk(audio_chunk_id="c", model_version="test", **span)
        segment = SpeechSegment(
            speech_segment_id="s",
            audio_chunk_id="c",
            model_version="test",
            diarization_scope_id="c",
            local_speaker_id="A",
            overlap=False,
            original_text="合成语句",
            **span,
        )
        return ASRResult("complete", (chunk,), (segment,))

    def speakers(self, audio, capture, asr):
        from ear_adapter.convert import SpeakerResult

        return (SpeakerResult("res", "c", "A", ("s",)),)

    def ambient(self, audio, capture):
        return ()


def test_same_recording_through_two_paired_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pairing = Pairing(tmp_path / "pairing")
    devices = ("synthetic-a", "synthetic-b")
    inbox = tmp_path / "materials"
    inbox.mkdir(mode=0o700)
    policy = tmp_path / "routes.json"
    policy.write_text(
        json.dumps(
            {
                "targets": [
                    {"id": target, "accepts": {kind: [1]}}
                    for kind, target in (("recording_audio", "speech"), ("gps_points", "places"))
                ],
                "routes": [
                    {
                        "source": f"phone:{device}",
                        "kind": kind,
                        "versions": [1],
                        "target": target,
                        "max_bytes": 65536,
                    }
                    for device in devices
                    for kind, target in (("recording_audio", "speech"), ("gps_points", "places"))
                ],
            }
        )
    )
    policy.chmod(0o600)
    monkeypatch.setenv("EAR_MATERIAL_ROOT", str(inbox))
    monkeypatch.setenv("EAR_MATERIAL_POLICY", str(policy))
    monkeypatch.setenv("EAR_INGEST_TOKEN", "test-only-shared")
    for name in (
        "EAR_INGEST_EVENT_URL",
        "EAR_INGEST_NOTIFY_URL",
        "EAR_INGEST_NATIVE_ROOT",
        "EAR_TRANSCRIPTION_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    spool = tmp_path / "spool"
    intake = RecordingIntake(spool)
    intake.arm_new_uploads()
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16000, 16000, "NONE", "not compressed"))
        wav.writeframes(bytes(32000))
    content = data.getvalue()
    base = {
        "Content-Type": "audio/wav",
        "X-Ear-Material-Kind": "recording_audio",
        "X-Ear-Material-Version": "1",
        "X-Ear-Material-Id": "shared-local-id",
        "X-Ear-Material-Captured-At": "2026-12-06T06:00:00Z",
        "X-Ear-Material-Ended-At": "2026-12-06T06:00:01Z",
    }
    ids: set[str] = set()
    with TestClient(create_app(pairing)) as client:
        for device in devices:
            code = parse_qs(urlsplit(pairing.invite("")).query)["code"][0]
            auth = client.post(
                "/api/v1/pair", headers={"X-Device-Id": device, "X-Ear-Invitation": code}
            )
            assert auth.status_code == 200
            headers = {
                **base,
                "X-Device-Id": device,
                "Authorization": "Bearer " + auth.json()["token"],
            }
            if device == devices[1]:
                wrong = {**headers, "X-Device-Id": devices[0]}
                assert client.post(PATH, content=content, headers=wrong).status_code == 401
            reply = client.post(PATH, content=content, headers=headers)
            assert reply.status_code == 200 and not reply.json()["duplicate"]
            ids.add(reply.json()["id"])
            again = client.post(PATH, content=content, headers=headers)
            assert again.status_code == 200 and again.json()["duplicate"]
            assert again.json()["id"] == reply.json()["id"]
            gps_headers = {
                **headers,
                "Content-Type": "application/json",
                "X-Ear-Material-Kind": "gps_points",
            }
            del gps_headers["X-Ear-Material-Ended-At"]
            gps_body = {
                "points": [
                    {
                        "sampled_at": base["X-Ear-Material-Captured-At"],
                        "latitude": 0,
                        "longitude": -12.5,
                    }
                ]
            }
            gps = client.post(PATH, headers=gps_headers, json=gps_body)
            assert gps.status_code == 200 and not gps.json()["duplicate"]
            # A different material receipt containing the same point exercises
            # storage idempotence independently of the inbox receipt check.
            gps_headers["X-Ear-Material-Id"] = "same-sample-in-new-export"
            assert client.post(PATH, headers=gps_headers, json=gps_body).status_code == 200
    assert len(ids) == 2
    queue = Inbox(inbox)
    storage = MemoryStorage().client("adapter")
    for _ in range(4):
        assert (
            queue.deliver_once("places", lambda job, stream: publish_gps(storage, job, stream))
            == "dispatched"
        )
    assert storage.count(Query("gps_point")) == 2
    period = window("2026-12-06T06:00:00Z", "2026-12-06T06:00:01Z")
    record_ids = set()
    for device in devices:
        channel = f"phone:{device}"
        listed = page(storage, "gps_point", period, channel, 1, None)
        assert listed["next_cursor"] is None
        (row,) = listed["items"]
        assert row["collection_channel_id"] == channel
        assert row["preprocessor_id"] == "material-gps" and row["preprocessor_version"] == "1"
        assert row["display_text"] == "定位：纬度 0.0°，经度 -12.5°。"
        record_ids.add(row["id"])
    assert len(record_ids) == 2
    assert [dispatch(inbox, "speech", spool) for _ in range(3)] == [
        "dispatched",
        "dispatched",
        "idle",
    ]
    with intake.worker() as worker:
        first, second = worker.claim(), worker.claim()
        assert first and second and first.id != second.id
        assert {first.collection_channel_id, second.collection_channel_id} == {
            "phone:synthetic-a",
            "phone:synthetic-b",
        }
        assert first.sha256 == second.sha256 and worker.claim() is None
        from datetime import timedelta

        from ear_adapter.config import AdapterConfig
        from ear_adapter.recording_worker import NativeRecordingPreparation
        from ear_contracts.native_audio import NATIVE_ADAPTER_VERSION
        from ear_contracts.sequential import SequentialRecord
        from ear_storage_client.wire import decode_request

        prepare = NativeRecordingPreparation(
            SyntheticRecognition(),
            AdapterConfig(channel="recording_intake", adapter_version=NATIVE_ADAPTER_VERSION),
            duration=lambda *_: timedelta(seconds=1),
        )
        for job in (first, second):
            with worker.open_audio(job) as stream:
                packet = prepare(job, stream)["native_batch"]
            assert isinstance(packet, str)
            ops, ctx = decode_request(packet)
            storage.write(ops, ctx).check()
        for job in (first, second):
            channel = job.collection_channel_id
            (transcript,) = storage.query(
                Query("transcript_segment", collection_channel_id=channel)
            ).items
            assert isinstance(transcript, SequentialRecord)
            linked = storage.get(transcript.payload["audio_ref_id"])
            assert isinstance(linked, SequentialRecord) and linked.collection_channel_id == channel
            listed = page(storage, "transcript_segment", period, channel, 1, None)
            assert [row["display_text"] for row in listed["items"]] == ["【说话人 A】合成语句"]
