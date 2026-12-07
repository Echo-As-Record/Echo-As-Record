"""Audio and GPS share the trusted writer but not one another's inputs or admission."""

import io
import json
import wave
from datetime import timedelta

import pytest
from ear_adapter.config import AdapterConfig
from ear_adapter.convert import AmbientEvent, SpeakerResult
from ear_adapter.ear_api import AudioChunk, Embedding, SpeechSegment
from ear_adapter.material_processing import enqueue_audio
from ear_adapter.native_pipeline import ASRResult
from ear_adapter.recording_intake import RecordingIntake
from ear_adapter.recording_worker import NativeRecordingPreparation, NativeRecordingPublication
from ear_adapter.result_view import recording_result
from ear_contracts import DataChanged
from ear_contracts.sequential import SequentialRecord
from ear_contracts.source_material import Material
from ear_location_attribution.matching import MatchConfig as GPSConfig
from ear_location_attribution.service import AttributionService as GPSService
from ear_materials import Inbox, Policy, Route
from ear_storage_client import Query
from geo_adapter.material_processing import publish_gps

from modules.preprocessing.location.tests.attribution_support import attr as place_match_for
from modules.preprocessing.recording.tests.attribution_support import (
    append,
    attr,
    feedback,
    present,
    setup,
    voice,
)

START = "2026-11-05T00:00:00Z"


class RecordedRecognition:
    def asr(self, audio, capture):
        times = {"started_at": capture.started_at, "ended_at": capture.ended_at}
        chunk = AudioChunk.model_validate(
            {"audio_chunk_id": "a", "model_version": "fixture", **times}
        )
        speech = SpeechSegment.model_validate(
            {
                "speech_segment_id": "sentence",
                "diarization_scope_id": "a",
                "local_speaker_id": "speaker",
                "audio_chunk_id": "a",
                "model_version": "fixture",
                "original_text": "synthetic speech",
                "language": None,
                "overlap": False,
                **times,
            }
        )
        return ASRResult("complete", (chunk,), (speech,))

    def speakers(self, audio, capture, asr):
        return (
            SpeakerResult(
                "resolution",
                "a",
                "speaker",
                ("sentence",),
                embedding=Embedding.model_validate(
                    {
                        "model_version": "fixture",
                        "values": [1.0] + [0.0] * 191,
                        "shape": [192],
                        "dtype": "float32",
                        "provenance": {
                            "preprocessing": "ear-speaker-concat-pcm16-mono16k-v1",
                            "normalization": "l2",
                            "speech_segment_ids": ["sentence"],
                        },
                    }
                ),
                sample_quality=0.9,
            ),
        )

    def ambient(self, audio, capture):
        return (
            AmbientEvent(
                "ambient",
                capture.started_at,
                capture.ended_at,
                "synthetic footsteps",
                "audioset-527",
                "fixture",
            ),
        )


@pytest.mark.parametrize("via_materials", [False, True])
def test_new_upload_and_same_time_gps_are_independent(tmp_path, via_materials):
    store, client, service = setup()
    gps = store.client("location_attribution")
    gps_service = GPSService.business(gps, config=GPSConfig(100))
    spool = RecordingIntake(tmp_path / "audio")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, 16000, 32000, "NONE", "not compressed"))
        f.writeframes(b"\x01\x00" * 32000)
    spool.arm_new_uploads()
    if via_materials:
        root = tmp_path / "materials"
        root.mkdir(mode=0o700)
        inbox = Inbox(root)
        source = "phone:shared-test"
        for kind, target, media, payload in (
            ("recording_audio", "recording", "audio/wav", buf.getvalue()),
            (
                "gps_points",
                "position",
                "application/json",
                json.dumps(
                    {"points": [{"sampled_at": START, "latitude": 0, "longitude": 0}]}
                ).encode(),
            ),
        ):
            policy = Policy(
                [Route(source=source, kind=kind, target=target, versions=(1,), max_bytes=256 << 10)]
            )
            material = Material(
                kind=kind,
                version=1,
                material_id="segment-1",
                captured_at=START,
                media_type=media,
                capture_id="one-capture",
            )
            assert inbox.accept(source, material, io.BytesIO(payload), policy).state == "accepted"
        assert (
            inbox.deliver_once("recording", lambda job, f: enqueue_audio(spool, job, f))
            == "dispatched"
        )
        [stored] = spool.recent_receipts()
        job_id = str(stored["id"])
        assert (
            inbox.deliver_once(
                "position", lambda job, f: publish_gps(store.client("adapter"), job, f)
            )
            == "dispatched"
        )
        point = next(
            e for e in store.events if isinstance(e, DataChanged) and e.data_type == "gps_point"
        )
    else:
        job_id = spool.accept(
            io.BytesIO(buf.getvalue()),
            collection_channel_id="synthetic-recording",
            source="fixture",
            source_id="audio-1",
            started_at=START,
            media_type="audio/wav",
        ).id
        point = append(store, "gps_point")
    assert not gps.query(Query("place_attribution")).items
    provider = RecordedRecognition()
    prepare = NativeRecordingPreparation(
        provider, AdapterConfig(), duration=lambda *_: timedelta(seconds=2)
    )
    published = NativeRecordingPublication(store.client("adapter"))
    with spool.worker() as worker:
        assert worker.run_one(prepare, published)
        assert not worker.run_one(prepare, published)
    audio = spool.published_audio_ref_id(job_id)
    assert audio is not None
    (sample,) = client.query(Query("voiceprint")).items
    assert isinstance(sample, SequentialRecord)
    before = recording_result(
        store.client("api"),
        audio,
        part="all",
        limit=32,
        transcript_cursor=None,
        ambient_cursor=None,
    )
    assert before["recording"]["start"] == START
    assert before["transcript"]["items"][0]["speaker"]["label"] == "未知说话人"
    assert before["ambient"]["items"][0]["label"] == "synthetic footsteps"
    assert set(before) == {"recording", "transcript", "ambient"}
    voice_event = next(
        e for e in store.events if isinstance(e, DataChanged) and e.data_id == sample.id
    )
    # A wrong-domain event must never update a relation or claim the other lane's progress.
    service.handle(point)
    gps_service.handle(voice_event)
    assert not client.is_processed("recording_attribution", point.event_id)
    assert not gps.is_processed("location_attribution", voice_event.event_id)
    service.handle(voice_event)
    person_match = attr(client, voice_event)
    assert person_match.payload["target_type"] == "person"
    assert gps.count(Query("place_attribution")) == 0
    gps_service.handle(point)
    place_match = place_match_for(gps, point)
    assert place_match.payload["target_type"] == "place"
    assert present(gps.get(place_match.payload["target_id"])).payload["is_unknown"] is True
    gps_service.handle(point)
    assert client.count(Query("person_attribution")) == gps.count(Query("place_attribution")) == 1
    after = recording_result(
        store.client("api"),
        audio,
        part="all",
        limit=32,
        transcript_cursor=None,
        ambient_cursor=None,
    )
    assert after["transcript"]["items"][0]["speaker"]["correction"]["subject_id"] == sample.id
    assert before["recording"] == after["recording"] and before["ambient"] == after["ambient"]
    # A single user correction updates this match and adds a future reference.
    other = append(store, payload=voice((0.0, 1.0) + (0.0,) * 190, model="fixture"))
    service.handle(other)
    old_other = attr(client, other)
    target = old_other.payload["target_id"]
    person = present(client.get(target))
    feedback(
        store,
        service,
        {
            "kind": "rename",
            "target_id": target,
            "name": "合成人物",
            "expected_version": person.version,
        },
    )
    feedback(
        store,
        service,
        {
            "kind": "correct_attribution",
            "subject_id": sample.id,
            "previous_target_id": person_match.payload["target_id"],
            "new_target_id": target,
            "expected_version": person_match.version,
        },
    )
    corrected = recording_result(
        store.client("api"),
        audio,
        part="transcript",
        limit=32,
        transcript_cursor=None,
        ambient_cursor=None,
    )
    shown = corrected["transcript"]["items"][0]
    assert shown["speaker"]["label"] == "合成人物"
    assert {k: shown[k] for k in ("id", "start", "end", "text")} == {
        k: before["transcript"]["items"][0][k] for k in ("id", "start", "end", "text")
    }
    assert attr(client, other) == old_other and place_match_for(gps, point) == place_match
    assert sample.id in present(client.get(target)).payload["references"]
    later = append(store, payload=dict(sample.payload))
    service.handle(later)
    assert attr(client, later).payload["target_id"] == target
