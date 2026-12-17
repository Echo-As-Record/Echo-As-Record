from __future__ import annotations

import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
import time
import wave
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO

import pytest
from ear_adapter import recognition_decode as decode
from ear_adapter import recognition_long as long
from ear_adapter.config import AdapterConfig
from ear_adapter.convert import FileRef
from ear_adapter.native_channels import CaptureInput
from ear_adapter.native_pipeline import ingest_native, native_audio_ref_id
from ear_adapter.recognition_decode import FFmpegDecoder
from ear_adapter.recognition_long import ChunkedRecognitionProvider, LongRecognitionError
from ear_adapter.recognition_process import GenerationTrace, RecognitionProcess
from ear_adapter.runtime import AlreadyIngested, Failed, Ingested
from ear_contracts import DataChanged
from ear_contracts.sequential import SequentialRecord
from ear_storage_client import MemoryStorage

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux recognition transport")
START = datetime(2030, 1, 1, 23, 59, 45, 123_456, tzinfo=UTC)
RATE = 16_000
CFG = AdapterConfig(
    collection_channel_id="synthetic:native",
    channel="octopus",
    adapter_version="ear-native/0.1.0+long-v1-fixture",
)

# Deterministic one-shot stand-in. Deliberately reuse the exact same upstream
# identifiers across windows, including speaker label and provenance references.
_WORKER = r"""
import io
import json
import sys
import wave
from datetime import datetime, timedelta
from pathlib import Path

log, mode, _, start, _, end = sys.argv[1:]
a = datetime.fromisoformat(start)
b = datetime.fromisoformat(end)
origin = datetime.fromisoformat('2030-01-01T23:59:45.123456Z')
with wave.open(io.BytesIO(sys.stdin.buffer.read()), 'rb') as wav:
    n = wav.getnframes()
    data = wav.readframes(n)
    assert wav.getframerate() == 16000 and wav.getnchannels() == 1 and wav.getsampwidth() == 2
    assert 16000 <= n <= 480000 and len(data) == 2 * n
assert start.endswith('Z') and end.endswith('Z')
assert abs((b-a).total_seconds() - n / 16000) <= 0.001
with Path(log).open('a') as f:
    print(f'{start} {end} {n}', file=f)
if mode == 'partial' and a != origin:
    print('{"status":"partial"}')
    sys.exit(3)
if mode == 'error' and a != origin:
    print('{"status":"failed"}')
    sys.exit(2)
if mode == 'slow' and a != origin:
    __import__('time').sleep(10)
if data.count(0) == len(data):
    print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[], segments=[]),
                          speakers=[], ambient=[])))
    sys.exit(0)
if mode == 'frame-pattern':
    frame = round((a-origin).total_seconds() * 16000)
    indices = (0, n//2, n-1)
    assert all(int.from_bytes(data[2*i:2*i+2], 'little') == (frame+i) % 32767 + 1
               for i in indices)
ch = dict(audio_chunk_id='repeated', started_at=start, ended_at=end, model_version='moss@fixture')
seg = dict(ch, speech_segment_id='segment', local_speaker_id='speaker_0',
           diarization_scope_id='repeated', original_text='synthetic', language=None, overlap=False)
vector = dict(model_version='ecapa@fixture', shape=[192], dtype='float32',
              values=[1.0]+[0.0]*191,
              provenance=dict(preprocessing='ear-speaker-concat-pcm16-mono16k-v1',
                              normalization='l2', speech_segment_ids=['segment']))
if mode == 'vector-space' and a != origin:
    vector['model_version'] = 'different@fixture'
if mode == 'degraded' and a != origin:
    vector = None
spk = dict(resolution_id='resolution', local_speaker_id='speaker_0',
           diarization_scope_id='repeated', evidence_segment_ids=['segment'], embedding=vector,
           sample_quality=0.8 if vector is not None else None)
event = dict(audio_event_id='ambient', started_at=start, ended_at=end,
             model_version='panns@fixture',
             taxonomy='audioset-527', original_label='tone')
print(json.dumps(dict(status='complete', asr=dict(status='complete', chunks=[ch], segments=[seg]),
                      speakers=[spk], ambient=[event])))
"""


def _capture(path: Path, end: datetime) -> CaptureInput:
    with path.open("rb") as inp:
        digest = hashlib.file_digest(inp, "sha256").hexdigest()
    return CaptureInput(
        "synthetic-capture",
        "synthetic-phone",
        "synthetic-record",
        "synthetic-group",
        START,
        end,
        "audio/mp4" if path.suffix == ".m4a" else "audio/wav",
        FileRef(path.name, digest, path.stat().st_size),
    )


def _wav(path: Path, frames: int, *, silent: bool = False, pattern: bool = False) -> None:
    block = b"\0\0" if silent else b"\x01\x02"
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, RATE, frames, "NONE", "not compressed"))
        for start in range(0, frames, RATE):
            n = min(RATE, frames - start)
            f.writeframesraw(
                b"".join(((i % 32767) + 1).to_bytes(2, "little") for i in range(start, start + n))
                if pattern
                else block * n
            )


def _provider(
    tmp_path: Path, *, mode: str = "ok", timeout: float = 120, ffmpeg: FFmpegDecoder | None = None
) -> ChunkedRecognitionProvider:
    return ChunkedRecognitionProvider(
        RecognitionProcess(
            (sys.executable, "-I", "-B", "-c", _WORKER, str(tmp_path / "calls"), mode),
            timeout=20,
        ),
        ffmpeg or FFmpegDecoder("/never/ffmpeg", "/never/ffprobe"),
        timeout=timeout,
        scratch_dir=str(tmp_path),
    )


def _ingest(
    tmp_path: Path,
    capture: CaptureInput,
    provider: ChunkedRecognitionProvider,
    store: MemoryStorage,
):
    return ingest_native(
        capture, root=tmp_path, provider=provider, storage=store.client("adapter"), config=CFG
    )


def _records(store: MemoryStorage) -> dict[str, list[SequentialRecord]]:
    client = store.client("adapter")
    events = [e for e in store.events if isinstance(e, DataChanged)]
    assert len({e.batch_id for e in events}) == 1
    by_type: dict[str, list[SequentialRecord]] = {}
    for event in events:
        record = client.get(event.data_id)
        assert isinstance(record, SequentialRecord)
        by_type.setdefault(record.data_type, []).append(record)
    return by_type


def test_rebalanced_windows_keep_every_frame_and_global_time(tmp_path: Path) -> None:
    path = tmp_path / "pattern.wav"
    n = 60 * RATE + 7
    _wav(path, n, pattern=True)
    media = _capture(path, START + timedelta(seconds=60, microseconds=437))
    provider = _provider(tmp_path, mode="frame-pattern")
    store = MemoryStorage()
    assert isinstance(_ingest(tmp_path, media, provider, store), Ingested)
    report = provider.last_report
    assert report is not None and not report.degraded and not report.gaps
    assert report.normalized_frames == n and report.source_codec == "pcm_s16le"
    assert [c.end_frame - c.first_frame for c in report.chunks] == [30 * RATE, 29 * RATE + 7, RATE]
    assert report.chunks[-1].ended_at == media.ended_at
    records = _records(store)
    audio = records["audio_ref"][0]
    assert audio.id == native_audio_ref_id(media, CFG)
    assert audio.payload["file_ref"] == media.file_ref.to_json()
    speakers = {speaker.id: speaker for speaker in records["local_speaker"]}
    voices = {voice.id: voice for voice in records["voiceprint"]}
    transcripts = records["transcript_segment"]
    assert len(speakers) == len(voices) == len(transcripts) == 3
    for t, c in zip(sorted(transcripts, key=lambda r: r.event_start), report.chunks, strict=True):
        assert t.payload["model_version"] == "moss@fixture"
        assert (t.event_start, t.event_end) == (c.started_at, c.ended_at)
        assert t.payload["upstream"]["audio_chunk_id"] == c.chunk_id
        assert t.payload["audio_ref_id"] == audio.id
        s = speakers[t.payload["local_speaker_id"]]
        assert s.payload["label"] == "speaker_0"
        assert s.payload["upstream"]["diarization_scope_id"] == c.chunk_id
        v = voices[t.payload["voiceprint_id"]]
        assert v.payload["transcript_segment_ids"] == [t.id]
        assert v.payload["embedding"]["provenance"]["speech_segment_ids"] == [
            t.payload["upstream"]["speech_segment_id"]
        ]
    assert isinstance(_ingest(tmp_path, media, provider, store), AlreadyIngested)
    assert len((tmp_path / "calls").read_text().splitlines()) == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == ["calls", "pattern.wav"]


@pytest.mark.parametrize(
    "mode, failure, states",
    [
        ("partial", "partial_chunk", ["complete", "partial", "unprocessed"]),
        ("error", "worker", ["complete", "failed", "unprocessed"]),
        ("slow", "deadline", ["complete", "failed", "unprocessed"]),
        ("vector-space", "results", ["complete", "complete", "complete"]),
    ],
)
def test_failure_never_publishes_verified_prefix(
    tmp_path: Path, mode: str, failure: str, states: list[str]
) -> None:
    path = tmp_path / "input.wav"
    _wav(path, 61 * RATE)
    capture = _capture(path, START + timedelta(seconds=61))
    provider = _provider(tmp_path, mode=mode, timeout=2 if mode == "slow" else 120)
    store = MemoryStorage()
    assert isinstance(_ingest(tmp_path, capture, provider, store), Failed)
    report = provider.last_report
    assert report is not None and report.degraded and report.failure == failure
    assert [c.status for c in report.chunks] == states
    assert report.chunks[0].segments == 1
    assert report.gaps == tuple(
        (c.started_at, c.ended_at) for c in report.chunks if c.status != "complete"
    )
    assert all(c.segments is None for c in report.chunks if c.status != "complete")
    assert not store.events
    assert store.client("adapter").get(native_audio_ref_id(capture, CFG)) is None


def test_combined_result_budget_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "input.wav"
    _wav(path, 61 * RATE)
    capture = _capture(path, START + timedelta(seconds=61))
    provider = _provider(tmp_path)
    monkeypatch.setattr(long, "_MAX_RECORDS", 8)
    store = MemoryStorage()
    assert isinstance(_ingest(tmp_path, capture, provider, store), Failed)
    assert provider.last_report is not None and provider.last_report.failure == "result_limit"
    assert [c.status for c in provider.last_report.chunks] == [
        "complete",
        "complete",
        "unprocessed",
    ]
    assert not store.events


def test_missing_voiceprint_and_clock_slop_remain_visible(tmp_path: Path) -> None:
    path = tmp_path / "input.wav"
    _wav(path, 31 * RATE)
    capture = _capture(path, START + timedelta(seconds=31, microseconds=500))
    provider = _provider(tmp_path, mode="degraded")
    store = MemoryStorage()
    assert isinstance(_ingest(tmp_path, capture, provider, store), Ingested)
    report = provider.last_report
    assert report is not None and report.failure is None and report.degraded
    assert report.gaps == ((START + timedelta(seconds=31), capture.ended_at),)
    assert [c.missing_voiceprints for c in report.chunks] == [0, 1]
    records = _records(store)
    assert len(records["voiceprint"]) == 1
    assert sum(t.payload["voiceprint_id"] is None for t in records["transcript_segment"]) == 1


def test_silence_is_complete_and_audio_ref_only(tmp_path: Path) -> None:
    path = tmp_path / "silence.wav"
    _wav(path, 31 * RATE, silent=True)
    capture = _capture(path, START + timedelta(seconds=31))
    provider = _provider(tmp_path)
    store = MemoryStorage()
    assert isinstance(_ingest(tmp_path, capture, provider, store), Ingested)
    assert set(_records(store)) == {"audio_ref"}
    report = provider.last_report
    assert report is not None and not report.degraded and len(report.chunks) == 2
    assert all(c.status == "complete" and c.segments == 0 for c in report.chunks)


def test_capture_over_limit_and_clock_mismatch_never_start_worker(tmp_path: Path) -> None:
    path = tmp_path / "input.wav"
    _wav(path, 31 * RATE)
    media = _capture(path, START + timedelta(seconds=31))
    provider = _provider(tmp_path)
    for end in (START + timedelta(minutes=31, microseconds=1), START + timedelta(seconds=30)):
        capture = replace(media, ended_at=end)
        with path.open("rb") as f, pytest.raises(LongRecognitionError) as result:
            provider.asr(f, capture)
        assert result.value.report.failure == "normalization"
        assert result.value.report.gaps == ((START, end),)
    assert not (tmp_path / "calls").exists()


def _assert_full_phone_capture(tmp_path: Path, path: Path, decoder: FFmpegDecoder | None) -> None:
    capture = _capture(path, START + timedelta(minutes=30))
    provider = _provider(tmp_path, ffmpeg=decoder)
    store = MemoryStorage()
    start = time.monotonic()
    outcome = _ingest(tmp_path, capture, provider, store)
    print(f"30-minute {path.suffix} chunked E2E: {time.monotonic() - start:.3f} s")
    assert isinstance(outcome, Ingested)
    assert outcome.written == Counter(
        audio_ref=1, transcript_segment=60, local_speaker=60, voiceprint=60, ambient_sound=60
    )
    report = provider.last_report
    assert report is not None and not report.degraded and len(report.chunks) == 60
    assert (
        report.normalized_frames == 1800 * RATE and report.chunks[-1].ended_at == capture.ended_at
    )
    assert report.source_codec == ("aac" if decoder is not None else "pcm_s16le")
    assert all(c.end_frame - c.first_frame == 30 * RATE for c in report.chunks)
    assert len((tmp_path / "calls").read_text().splitlines()) == 60
    audio = _records(store)["audio_ref"]
    assert len(audio) == 1 and audio[0].payload["file_ref"] == capture.file_ref.to_json()


def test_full_30minute_wav_e2e(tmp_path: Path) -> None:
    path = tmp_path / "phone.wav"
    _wav(path, 1800 * RATE)
    _assert_full_phone_capture(tmp_path, path, None)


def test_full_30minute_phone_m4a_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("requires local FFmpeg and ffprobe")
    for command in (ffmpeg, ffprobe):
        protocols = subprocess.check_output(
            [command, "-hide_banner", "-protocols"], text=True, timeout=5
        )
        if "fd" not in protocols.split():
            pytest.skip("requires FFmpeg fd protocol")
    path = tmp_path / "phone.m4a"
    subprocess.run(
        [
            ffmpeg,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=sample_rate=16000",
            "-t",
            "1800",
            "-threads",
            "1",
            "-c:a",
            "aac",
            "-b:a",
            "32k",
            str(path),
        ],
        check=True,
        timeout=60,
        env={**os.environ, "AV_LOG_FORCE_NOCOLOR": "1"},
    )
    seen = []
    run_to = decode._run_to

    def track_call(
        command: tuple[str, ...],
        source: BinaryIO,
        cap: int,
        deadline: float,
        *,
        sink: BinaryIO | None,
    ) -> tuple[bytearray, int]:
        assert fcntl.fcntl(source, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
        assert all(str(path) not in arg for arg in command)
        seen.append((command[0], sink is not None))
        return run_to(command, source, cap, deadline, sink=sink)

    monkeypatch.setattr(decode, "_run_to", track_call)
    _assert_full_phone_capture(tmp_path, path, FFmpegDecoder(ffmpeg, ffprobe, timeout=60))
    assert seen == [(ffprobe, False), (ffmpeg, True)]


_SESSION = r"""
import sys,json,os,time
from pathlib import Path
log,mode,flag,placement = sys.argv[1:]
assert placement == 'cpu-cpu-cpu' and flag in ('--session','--ear-placement')
assert flag == '--session'
stream=sys.stdin.buffer
while line:=stream.readline():
    start,end,n=line.decode().split()
    raw=stream.read(int(n))
    assert len(raw)==int(n) and raw[:4]==b'RIFF'
    frames=(len(raw)-44)//2
    with Path(log).open('a') as f: print(os.getpid(),frames,file=f)
    if mode=='timeout' and frames==480000: time.sleep(10)
    if mode=='extra': print('{}',flush=True)
    if mode=='all' or (mode=='bad-first' and start.endswith('45.123456Z')):
        print('{"status":"failed"}',flush=True)
    elif mode=='recover' and frames>=16000:
        print('{"status":"partial"}',flush=True)
    else:
        asr=dict(status='complete',chunks=[],segments=[])
        reply=dict(status='complete',asr=asr,speakers=[],ambient=[])
        print(' '*100000+json.dumps(reply),flush=True)
"""


def _resident(tmp_path: Path, mode: str, threshold: float = 1.0):
    process = RecognitionProcess(
        (
            sys.executable,
            "-I",
            "-B",
            "-c",
            _SESSION,
            str(tmp_path / "calls"),
            mode,
            "--ear-placement",
            "cpu-cpu-cpu",
        ),
        timeout=1 if mode == "timeout" else 5,
        private_scratch=str(tmp_path),
    )
    return ChunkedRecognitionProvider(
        process,
        FFmpegDecoder("/unused", "/unused"),
        resident=True,
        split_threshold=threshold,
        timeout=10,
        scratch_dir=str(tmp_path),
    )


def test_resident_odd_frames_recursive_exact_threshold_and_single_load(tmp_path):
    path = tmp_path / "input.wav"
    _wav(path, 2 * RATE + 1, silent=True)
    capture = _capture(path, START + decode._duration(2 * RATE + 1))
    provider = _resident(tmp_path, "recover")
    with path.open("rb") as f:
        assert provider.asr(f, capture).status == "complete"
        f.seek(0)
        assert provider.ambient(f, capture) == ()
    report = provider.last_report
    assert report and not report.degraded
    assert [(c.first_frame, c.end_frame) for c in report.chunks] == [
        (0, 8000),
        (8000, 16000),
        (16000, 24000),
        (24000, 32001),
    ]
    calls = [line.split() for line in (tmp_path / "calls").read_text().splitlines()]
    assert len({pid for pid, _ in calls}) == 1
    assert [int(n) for _, n in calls] == [32001, 16000, 16001, 8000, 8000, 8000, 8001]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["calls", "input.wav"]


@pytest.mark.parametrize("mode", ["bad-first", "timeout"])
def test_resident_lookahead_when_first_window_fails(tmp_path, mode):
    path = tmp_path / "input.wav"
    _wav(path, 32 * RATE, silent=True)
    capture = _capture(path, START + timedelta(seconds=32))
    provider = _resident(tmp_path, mode, threshold=10.5)
    with path.open("rb") as f:
        result = provider.asr(f, capture)
    report = provider.last_report
    assert report and report.failure is None and report.chunks[-1].status == "complete"
    assert report.chunks[-1].first_frame == 30 * RATE
    if mode == "bad-first":
        assert result.status == "partial" and result.gaps == report.gaps == (
            (START, START + timedelta(seconds=7.5)),
        )
    else:
        assert result.status == "complete" and not report.gaps
        assert len({line.split()[0] for line in (tmp_path / "calls").read_text().splitlines()}) == 2


@pytest.mark.parametrize("mode", ["all", "extra"])
def test_resident_no_valid_windows_or_broken_protocol_never_publishes(tmp_path, mode):
    path = tmp_path / "input.wav"
    _wav(path, RATE, silent=True)
    capture = _capture(path, START + timedelta(seconds=1))
    provider = _resident(tmp_path, mode)
    with path.open("rb") as f, pytest.raises(LongRecognitionError) as exc:
        provider.asr(f, capture)
    assert exc.value.report.failure == "worker"
    assert len(exc.value.report.chunks) == (2 if mode == "all" else 1)


_BUDGET_WORKER = r"""
import json, sys
assert sys.argv[-1] == '1:32:2048'
stream = sys.stdin.buffer
while True:
    if sys.argv[1] == '--session':
        header = stream.readline()
        if not header: break
        start, end, size = header.decode().split()
        raw = stream.read(int(size))
    else:
        assert sys.argv[1] == '--ear-placement'
        start, end = sys.argv[4], sys.argv[6]
        raw = stream.read()
    if len(raw) == 44+32000*3:
        stats = dict(budget=160,tokens=160,reason='token_limit',elapsed_ms=50)
        reply = dict(status='partial',generation=stats)
    else:
        assert len(raw) == 44+32000*1.5
        ch = dict(audio_chunk_id='a',started_at=start,ended_at=end,model_version='moss@fixture')
        reply = dict(status='complete',asr=dict(status='complete',chunks=[ch],segments=[]),
                     speakers=[],ambient=[],generation=dict(budget=128,tokens=10,reason='eos',elapsed_ms=4))
    print(json.dumps(reply),flush=True)
    if sys.argv[1] != '--session':break
"""


@pytest.mark.parametrize("resident", [True, False])
def test_bundled_generation_reports_include_replaced_parent(tmp_path, resident):
    path = tmp_path / "sample.wav"
    _wav(path, RATE * 3, silent=False)
    process = RecognitionProcess(
        (sys.executable, "-I", "-B", "-c", _BUDGET_WORKER, "--ear-placement", "cpu-cpu-cpu"),
        private_scratch=str(tmp_path),
    )
    provider = ChunkedRecognitionProvider(
        process,
        FFmpegDecoder("/unused", "/unused"),
        resident=resident,
        split_threshold=1,
        generation=(True, 32, 2048),
    )
    with path.open("rb") as f:
        assert provider.asr(f, _capture(path, START + timedelta(seconds=3))).status == "complete"
    report = provider.last_report
    assert report and not report.gaps
    assert [
        (v.frames, v.depth, v.reason, v.tokens, v.budget, v.retry) for v in report.attempts
    ] == [
        (48000, 0, "token_limit", 160, 160, True),
        (24000, 1, "eos", 10, 128, False),
        (24000, 1, "eos", 10, 128, False),
    ]


@pytest.mark.parametrize(
    "bad",
    [
        {"reason": "private"},
        {"tokens": True},
        {"elapsed_ms": -1},
        {"extra": "text"},
        {"budget": 1025},
        {"tokens": 1025},
        {"reason": "token_limit"},
    ],
)
def test_reject_inconsistent_generation_diagnostics(bad):
    trace = GenerationTrace((True, 32, 2048))
    trace.begin(480000, 0, True)
    row = dict(reason="eos", tokens=20, elapsed_ms=12, budget=1024)
    with pytest.raises(ValueError):
        trace.accept({"status": "complete", "generation": row | bad}, False)
    assert not trace.attempts


def test_fixed_generation_timeout_does_not_invent_counts():
    trace = GenerationTrace((False, 32, 2048))
    trace.begin(8000, 1, False)
    trace.timeout()
    (attempt,) = trace.attempts
    assert attempt.reason == "timeout" and not attempt.retry and attempt.budget == 2048
    assert attempt.tokens is attempt.elapsed_ms is None


_PARALLEL_WORKER = r"""
import io, json, sys, time, wave
mode = sys.argv[1]
origin = '2030-01-01T23:59:45.123456Z'

def reply(start, end, raw):
    with wave.open(io.BytesIO(raw), 'rb') as wav:
        n = wav.getnframes()
    if mode == 'stagger':
        time.sleep(0.32 if start == origin else 0.05)
    elif mode == 'split-second' and start != origin and n >= 480000:
        gen = dict(budget=1024, tokens=1024, reason='token_limit', elapsed_ms=9)
        return json.dumps(dict(status='partial', generation=gen))
    elif mode == 'cancel-tail':
        if start != origin:
            time.sleep(10)
    budget = min(2048, max(128, 64 + (n * 32 + 15999) // 16000))
    ch = dict(audio_chunk_id='w', started_at=start, ended_at=end, model_version='moss@fixture')
    seg = dict(ch, speech_segment_id='s0', local_speaker_id='S01', diarization_scope_id='w',
               original_text=f'text@{start}', language=None, overlap=False)
    return json.dumps(dict(
        status='complete',
        asr=dict(status='complete', chunks=[ch], segments=[seg]),
        speakers=[dict(resolution_id='r0', local_speaker_id='S01', diarization_scope_id='w',
                       evidence_segment_ids=['s0'], embedding=None, sample_quality=None)],
        ambient=[],
        generation=dict(budget=budget, tokens=12, reason='eos', elapsed_ms=5),
    ))

if '--session' in sys.argv:
    while line := sys.stdin.buffer.readline():
        start, end, size_s = line.decode('ascii').split()
        raw = sys.stdin.buffer.read(int(size_s))
        sys.stdout.write(reply(start, end, raw) + '\n')
        sys.stdout.flush()
    with open('clean_session_eof', 'w', encoding='utf-8') as marker:
        marker.write('ok')
    sys.exit(0)

start = sys.argv[sys.argv.index('--started-at') + 1]
end = sys.argv[sys.argv.index('--ended-at') + 1]
raw = sys.stdin.buffer.read()
print(reply(start, end, raw))
"""


def test_parallel_windows_match_serial_order_splits_trace_and_fast_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = RecognitionProcess(
        (
            sys.executable,
            "-I",
            "-B",
            "-c",
            _PARALLEL_WORKER,
            "stagger",
            "--ear-placement",
            "cpu-cpu-cpu",
        ),
        private_scratch=str(tmp_path),
    )
    for bad in (0, 17, True, False):
        with pytest.raises(ValueError, match="window policy"):
            ChunkedRecognitionProvider(proc, FFmpegDecoder("/u", "/u"), parallel_windows=bad)  # type: ignore[arg-type]

    path = tmp_path / "four.wav"
    _wav(path, 120 * RATE)
    capture = _capture(path, START + timedelta(seconds=120))

    def make(mode: str, parallel: int, *, resident: bool = False) -> ChunkedRecognitionProvider:
        shim = tmp_path / f"shim-{mode}-{parallel}-{int(resident)}.sh"
        worker_file = tmp_path / "parallel_worker.py"
        worker_file.write_text(_PARALLEL_WORKER, encoding="utf-8")
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -I -B "{worker_file}" "{mode}" "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o700)
        p = RecognitionProcess(
            (str(shim), "--ear-placement", "cpu-cpu-cpu"),
            private_scratch=str(tmp_path),
        )
        return ChunkedRecognitionProvider(
            p,
            FFmpegDecoder("/u", "/u"),
            scratch_dir=str(tmp_path),
            resident=resident,
            split_threshold=1.0,
            generation=(True, 32, 2048),
            stage="speech",
            parallel_windows=parallel,
        )

    t0 = time.monotonic()
    par_provider = make("stagger", 4)
    with path.open("rb") as f:
        par_asr = par_provider.asr(f, capture)
    par_elapsed = time.monotonic() - t0
    assert par_elapsed < 0.85

    ser_provider = make("stagger", 1)
    with path.open("rb") as f:
        ser_asr = ser_provider.asr(f, capture)
    assert par_asr == ser_asr
    assert par_provider.last_report == ser_provider.last_report

    # Resident parallel sessions release after each window and produce identical results.
    res_par = make("stagger", 2, resident=True)
    with path.open("rb") as f:
        res_asr = res_par.asr(f, capture)
    assert res_asr == ser_asr
    assert res_par.last_report == ser_provider.last_report

    # Split retries preserve exact leaf order and GenerationTrace attempts.
    split_par = make("split-second", 4)
    split_ser = make("split-second", 1)
    short = tmp_path / "two.wav"
    _wav(short, 60 * RATE)
    short_cap = _capture(short, START + timedelta(seconds=60))
    with short.open("rb") as f:
        r_par = split_par.asr(f, short_cap)
    with short.open("rb") as f:
        r_ser = split_ser.asr(f, short_cap)
    assert r_par == r_ser
    assert split_par.last_report == split_ser.last_report
    assert split_par.last_report is not None and len(split_par.last_report.attempts) == 4

    # Early stop on result_limit cancels speculative in-flight children promptly (< 1.5s vs 10s).
    monkeypatch.setattr(long, "_MAX_RECORDS", 2)
    cancel_provider = make("cancel-tail", 4)
    t_cancel = time.monotonic()
    with short.open("rb") as f, pytest.raises(LongRecognitionError) as exc:
        cancel_provider.asr(f, short_cap)
    assert time.monotonic() - t_cancel < 1.5
    assert exc.value.report.failure == "result_limit"
    assert [c.status for c in exc.value.report.chunks] == ["complete", "unprocessed"]


def test_parallel_resident_sessions_finish_cleanly_on_partial_splits_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from threading import Event, Thread

    from ear_adapter.recognition_process import RecognitionInterruptedError

    eof_log = tmp_path / "clean_eofs.log"
    spawn_log = tmp_path / "spawns.log"
    worker_src = (
        f"with open({str(spawn_log)!r}, 'a', encoding='utf-8') as _s: _s.write('1\\n')\n"
        + _PARALLEL_WORKER.replace(
            "with open('clean_session_eof', 'w', encoding='utf-8') as marker:\n"
            "        marker.write('ok')",
            f"with open({str(eof_log)!r}, 'a', encoding='utf-8') as _m: _m.write('1\\n')",
        )
    )
    worker_file = tmp_path / "resident_split_worker.py"
    worker_file.write_text(worker_src, encoding="utf-8")

    def make_resident(mode: str, *, stopping=None) -> ChunkedRecognitionProvider:
        shim = tmp_path / f"res-shim-{mode}.sh"
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -I -B "{worker_file}" "{mode}" "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o700)
        proc = RecognitionProcess(
            (str(shim), "--ear-placement", "cpu-cpu-cpu"),
            private_scratch=str(tmp_path),
        )
        return ChunkedRecognitionProvider(
            proc,
            FFmpegDecoder("/u", "/u"),
            scratch_dir=str(tmp_path),
            resident=True,
            split_threshold=8.0,
            generation=(True, 32, 2048),
            stage="speech",
            parallel_windows=4,
            stopping=stopping,
        )

    short = tmp_path / "two_res.wav"
    _wav(short, 60 * RATE)
    short_cap = _capture(short, START + timedelta(seconds=60))
    provider = make_resident("split-second")
    with short.open("rb") as f:
        result = provider.asr(f, short_cap)
    assert len(result.segments) == 3
    spawns = len(spawn_log.read_text(encoding="utf-8").splitlines())
    clean_eofs = len(eof_log.read_text(encoding="utf-8").splitlines())
    # All 4 resident session invocations (including the partial window before splitting)
    # must close stdin cleanly via finish() rather than killing the session mid-flight.
    assert spawns == 4 and clean_eofs == 4

    # Cooperative stop interrupts an in-flight parallel resident session promptly.
    stop_flag = Event()

    def trigger_stop() -> None:
        time.sleep(0.2)
        stop_flag.set()

    stopper = Thread(target=trigger_stop)
    stopper.start()
    t0 = time.monotonic()
    interrupted_provider = make_resident("cancel-tail", stopping=stop_flag.is_set)
    try:
        with short.open("rb") as f, pytest.raises(RecognitionInterruptedError):
            interrupted_provider.asr(f, short_cap)
    finally:
        stopper.join(timeout=2)
    assert time.monotonic() - t0 < 1.5
