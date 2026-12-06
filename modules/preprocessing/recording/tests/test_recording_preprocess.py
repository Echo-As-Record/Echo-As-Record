"""Private spool through real native conversion and SDK, with synthetic media/model."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import sys
import wave
from pathlib import Path

import httpx
import pytest
from ear_adapter import native_worker_cli as cli
from ear_adapter.recording_intake import CutoverRequired, RecordingIntake
from ear_contracts import DataChanged
from ear_storage_client import MemoryStorage, Query
from ear_storage_client.wire import decode_request, encode_result

_START = "2026-01-02T00:00:00Z"
_MODEL = """
import io, json, sys, wave
from pathlib import Path
log, _, start, _, end = sys.argv[1:]
with wave.open(io.BytesIO(sys.stdin.buffer.read())) as audio:
    assert audio.getparams()[:4] == (1, 2, 16000, 32000)
    assert len(audio.readframes(32000)) == 64000
with Path(log).open('a') as calls:
    print('synthetic', file=calls)
chunk = dict(audio_chunk_id='c', started_at=start, ended_at=end, model_version='fixture')
segment = dict(chunk, speech_segment_id='s', diarization_scope_id='c', local_speaker_id='l',
               original_text='synthetic speech', language=None, overlap=False)
speaker = dict(resolution_id='r', diarization_scope_id='c', local_speaker_id='l',
               evidence_segment_ids=['s'], sample_quality=0.9,
               embedding=dict(model_version='fixture', shape=[192], dtype='float32',
                              values=[1.0] + [0.0] * 191,
                              provenance=dict(preprocessing='ear-speaker-concat-pcm16-mono16k-v1',
                                              normalization='l2', speech_segment_ids=['s'])))
ambient = dict(audio_event_id='a', started_at=start, ended_at=end, model_version='fixture',
               taxonomy='audioset-527', original_label='synthetic tone')
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[chunk],
                      segments=[segment]), speakers=[speaker], ambient=[ambient])))
"""


def _wav(sample: int) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setparams((1, 2, 16000, 32000, "NONE", "not compressed"))
        wav.writeframes(sample.to_bytes(2, "little") * 32000)
    return out.getvalue()


def _upload(intake: RecordingIntake, sample: int, *, start: str = _START):
    return intake.accept(
        io.BytesIO(_wav(sample)),
        collection_channel_id="synthetic:worker",
        source="test",
        source_id=None,
        started_at=start,
        media_type="audio/wav",
    )


def test_cutover_excludes_previous_claims_and_resumes_only_new_ones(tmp_path: Path):
    intake = RecordingIntake(tmp_path / "spool")
    old = _upload(intake, 1)
    previously_committing = _upload(intake, 2)
    # Simulate a pre-cutover version of the spool with an abandoned write.
    with intake._db(write=True) as db:
        db.execute("UPDATE jobs SET state='committing' WHERE id=?", (previously_committing.id,))
    with pytest.raises(CutoverRequired), intake.worker():
        pytest.fail("unarmed worker opened")
    intake.arm_new_uploads()
    new = _upload(intake, 3, start="2000-01-01T00:00:00Z")  # capture time is not a gate
    duplicate = _upload(intake, 1)
    assert duplicate.duplicate and duplicate.id == old.id
    reopened = RecordingIntake(intake.root)
    reopened.arm_new_uploads()  # Never advances the watermark.
    with reopened.worker() as worker:
        claim = worker.claim()
        assert claim and claim.id == new.id
        worker.save_result(claim, {"private": "persisted"})
    calls = []

    def publish(job, result):
        assert result == {"private": "persisted"} and job.id == new.id
        calls.append(job.attempt)

    with reopened.worker() as worker:
        assert worker.run_one(lambda *_: pytest.fail("prepared twice"), publish)
        assert not worker.run_one(lambda *_: pytest.fail("claimed old job"), publish)
    assert calls == [2]
    assert reopened.get(old.id) == dict(id=old.id, state="queued", error=None, attempts=0)
    assert reopened.get(previously_committing.id) == dict(
        id=previously_committing.id, state="committing", error=None, attempts=0
    )
    assert reopened.published_audio_ref_id(old.id) is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux recognition worker")
@pytest.mark.parametrize("receipt_lost", [False, True])
def test_cli_audio_outputs_and_no_replay_after_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    receipt_lost: bool,
):
    intake = RecordingIntake(tmp_path / "spool")
    old = _upload(intake, 1)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    model, calls = tmp_path / "model.py", tmp_path / "calls"
    model.write_text(_MODEL)
    config = tmp_path / "config.json"
    config.touch(mode=0o600)
    config.write_text(
        json.dumps(
            {
                "spool_root": str(intake.root),
                "scratch_dir": str(scratch),
                "adapter_version": "ear-native/0.1.0+synthetic",
                "offline_isolated": True,
                "launcher_argv": [sys.executable, "-I", "-B", str(model), str(calls)],
                "ffmpeg_path": sys.executable,
                "ffprobe_path": sys.executable,  # not used for WAV
                "storage_url": "http://127.0.0.1:1",
                "storage_token": "s" * 43,
            }
        )
    )

    def command(args, status, code=0):
        assert cli.main(args) == code
        output = capsys.readouterr()
        assert not output.err and str(tmp_path) not in output.out
        assert json.loads(output.out)["status"] == status

    args = ["--config", str(config), "--once"]
    monkeypatch.setattr(cli, "_transport", lambda: pytest.fail("contacted unarmed Storage"))
    command(args, "cutover_required", 1)
    command(["--arm-new-uploads", str(intake.root)], "armed")
    context = intake.accept(
        io.BytesIO(gzip.compress(b'{"fixture":"not audio"}\n')),
        collection_channel_id="synthetic:worker",
        source="test",
        source_id=None,
        started_at=_START,
        media_type="application/gzip",
        kind="context",
    )
    new = _upload(intake, 2)
    assert not calls.exists()
    memory = MemoryStorage()
    storage = memory.client("adapter")
    writes = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/recording-publish/identity":
            return httpx.Response(200, json={"codec": 1, "scope": "recording_publish"})
        assert request.url.path == "/v1/batches"
        wire = json.loads(request.content)
        writes.append(wire.pop("request_id"))
        assert intake.get(new.id) == dict(id=new.id, state="committing", error=None, attempts=1)
        ops, write_context = decode_request(json.dumps(wire))
        result = storage.write(ops, write_context)
        assert result.ok
        if receipt_lost:
            return httpx.Response(503, text="private diagnostic")
        return httpx.Response(200, content=encode_result(result))

    monkeypatch.setattr(cli, "_transport", lambda: httpx.MockTransport(respond))
    command(args, "processed")
    command(args, "idle")
    assert writes == [new.id] and calls.read_text().splitlines() == ["synthetic"]
    assert not list(scratch.iterdir())
    assert intake.get(old.id) == dict(id=old.id, state="queued", error=None, attempts=0)
    assert intake.get(context.id) == dict(id=context.id, state="archived", error=None, attempts=0)
    assert intake.get(new.id) == dict(
        id=new.id,
        state="blocked" if receipt_lost else "succeeded",
        attempts=1,
        error="commit_unknown" if receipt_lost else None,
    )

    (audio,) = storage.query(Query("audio_ref")).items
    assert intake.published_audio_ref_id(new.id) == (None if receipt_lost else audio.id)
    assert audio.payload["upstream"]["capture_id"] == new.id
    ref = audio.payload["file_ref"]
    raw = (intake.root / ref["path"]).read_bytes()
    assert raw == _wav(2) and ref["sha256"] == hashlib.sha256(raw).hexdigest()
    where = {"audio_ref_id": audio.id}
    (segment,) = storage.query(Query("transcript_segment", where=where)).items
    (speaker,) = storage.query(Query("local_speaker", where=where)).items
    (voiceprint,) = storage.query(Query("voiceprint", where=where)).items
    (ambient,) = storage.query(Query("ambient_sound", where=where)).items
    assert (
        segment.payload["local_speaker_id"] == voiceprint.payload["local_speaker_id"] == speaker.id
    )
    assert segment.payload["voiceprint_id"] == voiceprint.id
    assert list(voiceprint.payload["transcript_segment_ids"]) == [segment.id]
    assert segment.payload["text"] == "synthetic speech"
    assert ambient.payload["label"] == "synthetic tone"
    events = [event for event in memory.events if isinstance(event, DataChanged)]
    assert len(events) == 5 and len({event.batch_id for event in events}) == 1
    assert {event.data_type for event in events} == {
        "audio_ref",
        "transcript_segment",
        "local_speaker",
        "voiceprint",
        "ambient_sound",
    }
