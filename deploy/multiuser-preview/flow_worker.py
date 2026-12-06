"""Synthetic-only lane runner. Never point it at an API recording intake or live Storage.

Run with --config /absolute/private.json init, then once/loop. A trusted lane
bridge may call submit/status with a predefined clip ID, never with audio bytes.
The lane's Storage service is responsible for its own outbox/JetStream relay.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import wave
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

RATE = 16_000
CLIP_SECONDS = 60
MAX_CLIPS = 24  # Below the stock recording intake's 25-receipt inspection limit.
PROFILE = "preview-synthetic"
MODEL = "synthetic/preview"
SOURCE = "preview_flow"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
CLIP_ID = re.compile(r"clip-(1[0-9]{2})")
UTC_TIME = re.compile(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
TEXT = "Synthetic waveform {}"


class Refused(ValueError):
    """Only fixed, non-sensitive diagnostics are surfaced to the operator."""


def require(ok: bool, code: str) -> None:
    if not ok:
        raise Refused(code)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def _path(value: Any) -> Path:
    require(isinstance(value, str), "absolute_path_required")
    path = Path(value)
    require(
        path.is_absolute()
        and path != Path("/")
        and path.as_posix() == value
        and path.resolve() == path,
        "unsafe_path",
    )
    return path


def _private_file(path: Path, limit: int, *, mode: int = 0o600) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == mode
            and info.st_nlink == 1
            and info.st_size <= limit,
            "unsafe_private_file",
        )
        raw = stream.read(limit + 1)
        require(len(raw) == info.st_size, "private_file_changed")
        return raw


def _read_json(path: Path) -> Any:
    return json.loads(_private_file(path, 8192), object_pairs_hook=_pairs)


def _write_json(path: Path, value: Any) -> None:
    # Atomic replacement, including across process/host failure after fsync.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".flow-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json.dumps(value, sort_keys=True).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)


def _origin(value: Any, lane: str) -> str:
    require(isinstance(value, str) and value.isascii(), "invalid_storage_origin")
    url = urlsplit(value)
    # The native CLI permits cleartext only at literal loopback addresses. Do
    # not accept arbitrary configured endpoints, proxies, redirects or paths.
    preview_host = f"storage-{lane}"
    host = url.hostname
    require(
        host is not None
        and url.path in ("", "/")
        and not url.query
        and not url.fragment
        and url.username is None
        and url.password is None
        and (url.port is None or url.port > 0)
        and (
            (host in {"127.0.0.1", "::1"} and url.scheme == "http")
            or (host == preview_host and url.scheme == "https")
        )
        and re.fullmatch(r"https?://(?:127\.0\.0\.1|\[::1\]|storage-[ab])(?::[0-9]+)?/?", value)
        is not None,
        "invalid_storage_origin",
    )
    return value.rstrip("/")


def _time(value: Any) -> datetime:
    require(
        isinstance(value, str) and UTC_TIME.fullmatch(value) is not None,
        "fixture_start_must_be_utc_seconds",
    )
    return datetime.fromisoformat(value)


def _utc(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class Settings:
    lane: str
    spool: Path
    fixture_start: datetime
    clip_count: int
    storage_url: str
    recording_token: str = field(repr=False)
    extraction_token: str = field(repr=False)
    gateway_token: str = field(repr=False)
    feedback_token: str = field(repr=False)
    ticks: int = 4
    poll_seconds: int = 2

    @classmethod
    def read(cls, path: Path) -> Settings:
        data = _read_json(_path(str(path)))
        keys = {
            "lane",
            "spool",
            "fixture_start",
            "storage_url",
            "recording_token",
            "extraction_token",
            "gateway_token",
            "feedback_token",
        }
        require(
            isinstance(data, dict)
            and keys <= data.keys()
            and data.keys() <= keys | {"clip_count", "ticks", "poll_seconds"},
            "invalid_config_keys",
        )
        lane, start = data["lane"], _time(data["fixture_start"])
        require(lane in ("a", "b"), "invalid_lane")
        limits = [data.get("clip_count", 8), data.get("ticks", 4), data.get("poll_seconds", 2)]
        require(
            all(
                type(n) is int and 1 <= n <= cap
                for n, cap in zip(limits, (MAX_CLIPS, 8, 30), strict=True)
            ),
            "invalid_limits",
        )
        count, ticks, interval = limits
        require(
            start.date() == (start + timedelta(seconds=120 * count - 60)).date(),
            "fixture_window_crosses_utc_day",
        )
        tokens = [
            data[k]
            for k in ("recording_token", "extraction_token", "gateway_token", "feedback_token")
        ]
        require(
            all(isinstance(t, str) and TOKEN.fullmatch(t) for t in tokens)
            and len(set(tokens)) == 4,
            "invalid_lane_credentials",
        )
        return cls(
            lane,
            _path(data["spool"]),
            start,
            count,
            _origin(data["storage_url"], lane),
            *tokens,
            ticks=ticks,
            poll_seconds=interval,
        )

    @property
    def native_spool(self) -> Path:
        return self.spool / "intake"

    def samples(self) -> range:
        return range(101, 101 + self.clip_count)

    def sample(self, clip: str) -> int:
        match = CLIP_ID.fullmatch(clip)
        require(match is not None, "unknown_clip")
        assert match is not None
        value = int(match[1])
        require(value in self.samples(), "unknown_clip")
        return value

    def bounds(self, sample: int) -> tuple[datetime, datetime]:
        start = self.fixture_start + timedelta(seconds=120 * (sample - 101))
        return start, start + timedelta(seconds=CLIP_SECONDS)

    def identity(self, key: str) -> str:
        # Deterministic UUIDv7: fixture timestamp + a domain-separated lane/key digest.
        ms = int(self.fixture_start.timestamp()) * 1000
        salt = f"ear-preview-flow-v1:{self.lane}:{_utc(self.fixture_start)}:{key}"
        bits = int.from_bytes(hashlib.sha256(salt.encode()).digest()[:10], "big")
        value = (ms << 80) | (7 << 76) | (bits & ((1 << 76) - 1))
        return str(UUID(int=(value & ~(3 << 62)) | (2 << 62)))


def synthetic_wav(sample: int, seconds: int = CLIP_SECONDS) -> bytes:
    require(
        type(sample) is int and 101 <= sample <= 199 and seconds in (30, CLIP_SECONDS),
        "invalid_fixture_wave",
    )
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        audio.writeframes(sample.to_bytes(2, "little") * (RATE * seconds))
    return stream.getvalue()


def validate_wav(raw: bytes, seconds: int = CLIP_SECONDS) -> int:
    # Comparing every byte rejects hidden chunks, trailing data, and any nonfixture sample.
    sample = int.from_bytes(raw[44:46], "little")
    require(
        101 <= sample <= 199 and raw == synthetic_wav(sample, seconds),
        "non_synthetic_wave_rejected",
    )
    return sample


def recognize(args: list[str]) -> None:
    # Stock long-WAV processing forwards the 60s recording as two 30s chunks.
    require(
        len(args) == 4 and args[0::2] == ["--started-at", "--ended-at"],
        "invalid_recognition_arguments",
    )
    start, end = args[1::2]
    require(_time(end) - _time(start) == timedelta(seconds=30), "invalid_recognition_interval")
    sample = validate_wav(sys.stdin.buffer.read(44 + 30 * RATE * 2 + 1), 30)
    chunk = {
        "audio_chunk_id": "chunk",
        "model_version": PROFILE,
        "started_at": start,
        "ended_at": end,
    }
    segment = {
        **chunk,
        "speech_segment_id": "segment",
        "diarization_scope_id": "chunk",
        "local_speaker_id": "speaker",
        "original_text": TEXT.format(sample),
        "language": "en",
        "overlap": False,
    }
    speaker = {
        "resolution_id": "resolution",
        "diarization_scope_id": "chunk",
        "local_speaker_id": "speaker",
        "evidence_segment_ids": ["segment"],
        "embedding": None,
        "sample_quality": None,
    }
    print(
        json.dumps(
            {
                "status": "complete",
                "asr": {"status": "complete", "chunks": [chunk], "segments": [segment]},
                "speakers": [speaker],
                "ambient": [],
            }
        )
    )


def _directory(path: Path) -> None:
    require(_path(str(path)) == path, "unsafe_spool_path")
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.geteuid(),
        "spool_must_be_private",
    )


@contextmanager
def spool_lock(cfg: Settings, *, create: bool = False) -> Iterator[None]:
    if create:
        cfg.spool.mkdir(mode=0o700, exist_ok=True)
    _directory(cfg.spool)
    # Lock the directory inode, not a replaceable path. Native recording has
    # its own separate intake lock; UI commands use only this outer lock.
    fd = os.open(cfg.spool, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        marker = cfg.spool / "flow.json"
        identity = {
            "version": 1,
            "lane": cfg.lane,
            "fixture_start": _utc(cfg.fixture_start),
            "clip_count": cfg.clip_count,
            "storage_url": cfg.storage_url,
        }
        if create and not marker.exists():
            require(next(cfg.spool.iterdir(), None) is None, "spool_not_empty")
            _write_json(marker, identity)
        require(_read_json(marker) == identity, "spool_identity_mismatch")
        yield
    finally:
        os.close(fd)


def native(*args: str) -> str:
    nearby = Path(sys.executable).with_name("ear-native-worker")
    command = str(nearby) if nearby.is_file() else shutil.which("ear-native-worker")
    require(command is not None and Path(command).is_absolute(), "native_worker_missing")
    assert command is not None
    result = subprocess.run([command, *args], env={}, capture_output=True, timeout=40, check=False)
    require(
        result.returncode == 0 and not result.stderr and len(result.stdout) <= 4096,
        "native_worker_failed",
    )
    status = json.loads(result.stdout).get("status")
    require(status in {"armed", "processed", "idle"}, "invalid_native_result")
    return status


def initialize(cfg: Settings) -> None:
    with spool_lock(cfg, create=True):
        for path in (cfg.native_spool, cfg.spool / "scratch"):
            path.mkdir(mode=0o700, exist_ok=True)
            _directory(path)
        require(native("--arm-new-uploads", str(cfg.native_spool)) == "armed", "arming_failed")


def _clip_marker(cfg: Settings, sample: int) -> Path:
    return cfg.spool / f"clip-{sample}.json"


def _clip_state(cfg: Settings, sample: int) -> dict[str, Any] | None:
    from ear_contracts import is_id

    try:
        state = _read_json(_clip_marker(cfg, sample))
    except FileNotFoundError:
        return None
    require(
        isinstance(state, dict)
        and state.keys() == {"receipt_id", "feedback_submitted"}
        and (state["receipt_id"] is None or is_id(state["receipt_id"]))
        and type(state["feedback_submitted"]) is bool
        and not (state["receipt_id"] is None and state["feedback_submitted"]),
        "invalid_clip_state",
    )
    return state


def enqueue(cfg: Settings, intake: Any, sample: int) -> dict[str, Any]:
    state = _clip_state(cfg, sample)
    marker = _clip_marker(cfg, sample)
    if state is None:
        # Durable intent before the stock intake commits. If interrupted after
        # accept, replaying identical bytes and source returns the same receipt.
        state = {"receipt_id": None, "feedback_submitted": False}
        _write_json(marker, state)
    if state["receipt_id"] is None:
        start, end = cfg.bounds(sample)
        raw = synthetic_wav(sample)
        receipt = intake.accept(
            io.BytesIO(raw),
            collection_channel_id="demo:stock-recording",
            source=SOURCE,
            source_id=f"clip-{sample}",
            started_at=_utc(start),
            ended_at=_utc(end),
            media_type="audio/wav",
        )
        state["receipt_id"] = receipt.id
        _write_json(marker, state)
    return state


def clip_status(cfg: Settings, intake: Any, sample: int) -> dict[str, Any]:
    state = _clip_state(cfg, sample)
    receipt = intake.get(state["receipt_id"]) if state and state["receipt_id"] else None
    start, end = cfg.bounds(sample)
    return {
        "clip": f"clip-{sample}",
        "start": _utc(start),
        "end": _utc(end),
        "state": receipt["state"] if receipt else "not_submitted",
        "receipt_id": receipt["id"] if receipt else None,
        "audio_ref_id": intake.published_audio_ref_id(receipt["id"]) if receipt else None,
        "feedback_id": cfg.identity(f"feedback:{sample}")
        if state and state["feedback_submitted"]
        else None,
    }


def _load_clips(cfg: Settings, intake: Any) -> dict[str, tuple[int, dict[str, Any]]]:
    clips = {}
    for sample in cfg.samples():
        if _clip_state(cfg, sample) is not None:
            state = enqueue(cfg, intake, sample)
            clips[state["receipt_id"]] = (sample, state)
    receipts = intake.recent_receipts()
    require({row["id"] for row in receipts} == clips.keys(), "unrecognized_spool_receipt")
    for row in receipts:
        if row["state"] in {"queued", "processing", "committing"}:
            sample, _ = clips[row["id"]]
            expected = synthetic_wav(sample)
            name = hashlib.sha256(expected).hexdigest() + ".wav"
            raw = _private_file(cfg.native_spool / "blobs" / name, len(expected), mode=0o400)
            require(raw == expected, "non_synthetic_spool_blob")
    return clips


def run_native(cfg: Settings) -> str:
    from ear_adapter.native_pipeline import NATIVE_ADAPTER_VERSION

    # The derived native configuration is sensitive and need not persist on the spool.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ear-preview-native-") as directory:
        path = Path(directory) / "worker.json"
        _write_json(
            path,
            {
                "spool_root": str(cfg.native_spool),
                "scratch_dir": str(cfg.spool / "scratch"),
                "offline_isolated": True,
                "adapter_version": f"{NATIVE_ADAPTER_VERSION}+{PROFILE}",
                "launcher_argv": [
                    sys.executable,
                    "-I",
                    "-B",
                    str(Path(__file__).resolve()),
                    "_recognize",
                ],
                # Canonical WAV uses the stock pure-WAV path. These
                # executables cannot normalize arbitrary media.
                "ffmpeg_path": "/usr/bin/false",
                "ffprobe_path": "/usr/bin/false",
                "storage_url": cfg.storage_url,
                "storage_token": cfg.recording_token,
            },
        )
        return native("--config", str(path), "--once")


def _command(cfg: Settings, sample: int):
    from ear_extraction.domain import Command, Interval

    start, end = cfg.bounds(sample)
    return Command(kind="extract", interval=Interval(start=start, end=end))


def _feedback(cfg: Settings, sample: int):
    from ear_contracts import NewRawRecord, Source

    start, _ = cfg.bounds(sample)
    return NewRawRecord(
        id=cfg.identity(f"feedback:{sample}"),
        data_type="feedback",
        event_start=start,
        event_end=start,
        source=Source(device=f"api_{SOURCE}_{cfg.lane}", channel="api", user="default"),
        adapter_version="api-v1",
        dedup_key=f"{SOURCE}:{cfg.lane}:{_utc(cfg.fixture_start)}:clip-{sample}",
        payload={"module": "extraction", "command": _command(cfg, sample).model_dump(mode="json")},
    )


def _is_own_feedback(record: Any, expected: Any) -> bool:
    from ear_contracts import RawRecord

    return isinstance(record, RawRecord) and all(
        getattr(record, key) == getattr(expected, key)
        for key in (
            "id",
            "data_type",
            "event_start",
            "event_end",
            "source",
            "adapter_version",
            "payload",
        )
    )


def submit_feedback(cfg: Settings, client: Any, sample: int) -> None:
    from ear_storage_client import AppendRaw, Context

    expected = _feedback(cfg, sample)
    existing = client.get(expected.id)
    if existing is not None:
        require(_is_own_feedback(existing, expected), "feedback_identity_collision")
        return
    result = client.write(
        [AppendRaw(expected)], Context.feedback(expected.id), request_id=expected.id
    ).check()
    require(len(result.results) == 1 and result[0].id == expected.id, "feedback_receipt_mismatch")


def verify_evidence(cfg: Settings, storage: Any, sample: int, audio_id: str):
    from ear_adapter.native_pipeline import NATIVE_ADAPTER_VERSION
    from ear_contracts.sequential import SequentialRecord
    from ear_storage_client import Query, TimeRange

    start, end = cfg.bounds(sample)
    expected_version = f"{NATIVE_ADAPTER_VERSION}+{PROFILE}".split("/", 1)[1]
    audio = storage.get(audio_id)
    require(
        isinstance(audio, SequentialRecord)
        and audio.data_type == "audio_ref"
        and audio.collection_channel_id == "demo:stock-recording"
        and audio.preprocessor_id == "recording"
        and audio.preprocessor_version == expected_version
        and (audio.event_start, audio.event_end) == (start, end)
        and audio.payload.get("file_ref", {}).get("sha256")
        == hashlib.sha256(synthetic_wav(sample)).hexdigest(),
        "foreign_audio_reference",
    )
    page = storage.query(
        Query(
            "transcript_segment",
            collection_channel_id=audio.collection_channel_id,
            time=TimeRange(start, end),
            limit=3,
        )
    )
    require(len(page.items) == 2 and page.next_cursor is None, "unexpected_transcript_count")
    middle = start + timedelta(seconds=30)
    rows = sorted(page.items, key=lambda row: row.event_start)
    for row, bounds in zip(rows, ((start, middle), (middle, end)), strict=True):
        require(
            isinstance(row, SequentialRecord)
            and row.collection_channel_id == audio.collection_channel_id
            and row.preprocessor_id == "recording"
            and row.preprocessor_version == expected_version
            and (row.event_start, row.event_end) == bounds
            and row.payload.get("text") == TEXT.format(sample)
            and row.payload.get("audio_ref_id") == audio_id,
            "foreign_transcript_evidence",
        )
    return rows


class SyntheticProvider:
    def __init__(self, cfg: Settings, storage: Any, published: dict[str, tuple[int, str]]):
        self.cfg, self.storage, self.published = cfg, storage, published

    def _answer(self, call: Any, model: str) -> dict[str, Any]:
        require(
            model == MODEL
            and call.module == "extraction"
            and call.root_feedback_id in self.published
            and call.depth == 0
            and call.request_event_id is None
            and not call.additional_causes,
            "non_preview_model_call",
        )
        sample, audio_id = self.published[call.root_feedback_id]
        rows = verify_evidence(self.cfg, self.storage, sample, audio_id)
        from ear_contracts import format_utc

        expected = [
            {
                "id": row.id,
                "event_start": format_utc(row.event_start),
                "event_end": format_utc(row.event_end),
                "text": TEXT.format(sample),
            }
            for row in rows
        ]
        require(call.data.get("evidence") == expected, "non_fixture_model_evidence")
        ids = [row.id for row in rows]
        if call.purpose == "segmentation":
            return {
                "activities": [
                    {
                        "start": expected[0]["event_start"],
                        "end": expected[-1]["event_end"],
                        "title_md": TEXT.format(sample),
                        "evidence_ids": ids,
                    }
                ]
            }
        require(call.purpose == "generation", "non_preview_model_purpose")
        return {
            "body_md": f"# Preview notes\n\n{TEXT.format(sample)}. Fabricated evidence only.",
            "evidence_ids": ids,
        }

    def complete(self, call: Any, *, model: str, timeout: float):
        from ear_llm_gateway import ProviderResult

        return ProviderResult(self._answer(call, model))


class LocalGatewayPort:
    """Run the real Gateway in process. No listener, fallback or vendor transport."""

    model = "default"

    def __init__(self, gateway: Any, token: str):
        from ear_extraction.model_io import SYSTEM

        self.gateway, self.token, self.system = gateway, token, SYSTEM

    def complete(self, call: Any) -> dict[str, Any]:
        from ear_llm_gateway import CallRequest

        request = CallRequest.model_validate(
            {**call.model_dump(mode="json"), "model": self.model, "system": self.system}
        )
        reply = self.gateway.complete(self.token, request)
        require(
            reply["record_saved"] is True and reply["call_id"] == request.call_id,
            "gateway_receipt_mismatch",
        )
        return reply["output"]

    def reconcile(self, call_id: str) -> dict[str, Any]:
        return self.gateway.reconcile(self.token, call_id)


def _seed_rule(cfg: Settings, storage: Any) -> str:
    from ear_contracts import SemanticRecord
    from ear_extraction.domain import Rule
    from ear_storage_client import Context, Create

    rule_id = cfg.identity("rule")
    rule = Rule(scope="Synthetic preview clips", instruction="Write grounded synthetic notes.")
    payload = rule.model_dump(mode="json")
    existing = storage.get(rule_id)
    if existing is None:
        storage.write(
            [Create("rule", rule_id, payload)], Context.system(), request_id=rule_id
        ).check()
    else:
        require(
            isinstance(existing, SemanticRecord)
            and existing.data_type == "rule"
            and existing.payload == payload
            and not existing.superseded,
            "preview_rule_mismatch",
        )
    return rule_id


def run(cfg: Settings, *, loop: bool, stop: Event) -> None:
    from ear_adapter.recording_intake import RecordingIntake
    from ear_contracts import DataChanged
    from ear_extraction.domain import Interval
    from ear_extraction.orchestration import CONSUMER, ExtractionService
    from ear_extraction.worker import tick
    from ear_llm_gateway import Gateway
    from ear_llm_gateway.journal import Journal
    from ear_storage_client import Query
    from ear_storage_client.remote import RemoteStorageClient
    from ear_storage_client.remote_errors import CommitUnknown, ServiceUnavailable

    def remote(token: str, module: str) -> RemoteStorageClient:
        return RemoteStorageClient(token, cfg.storage_url, module=module, timeout=6)

    with ExitStack() as stack:
        with spool_lock(cfg):
            journal = stack.enter_context(closing(Journal(str(cfg.spool / "gateway.sqlite3"))))
            intake = RecordingIntake(cfg.native_spool)
        extraction = stack.enter_context(remote(cfg.extraction_token, "extraction"))
        writer = stack.enter_context(remote(cfg.gateway_token, "llm_gateway"))
        feedback = stack.enter_context(remote(cfg.feedback_token, "api"))
        published: dict[str, tuple[int, str]] = {}
        engine = Gateway(
            callers=lambda token: remote(token, "extraction"),
            writer=writer,
            provider=SyntheticProvider(cfg, extraction, published),
            journal=journal,
            aliases={"default": MODEL},
            concurrency=1,
            attempts=1,
            timeout=4,
            global_rpm=120,
            caller_rpm=120,
        )
        service = ExtractionService(
            extraction,
            LocalGatewayPort(engine, cfg.extraction_token),
            transcript_only=True,
            activity_min_duration_minutes=1,
            transcript_max_calls=2,
            transcript_summary_rule_id=_seed_rule(cfg, extraction),
            max_input_chars=8192,
            transcript_allowed_windows=tuple(
                Interval(start=start, end=end) for start, end in map(cfg.bounds, cfg.samples())
            ),
            max_attempts=1,
        )

        def admit(event: Any) -> None:
            # The stock subscription's subjects can include browser feedback and
            # reevaluations. They are not work for this synthetic-only worker.
            if (
                not isinstance(event, DataChanged)
                or event.data_type != "feedback"
                or event.operation != "created"
                or event.data_id not in published
            ):
                return
            sample, audio_id = published[event.data_id]
            require(
                _is_own_feedback(extraction.get(event.data_id), _feedback(cfg, sample)),
                "foreign_feedback",
            )
            verify_evidence(cfg, extraction, sample, audio_id)
            service.handle_event(event)

        subscribed = False
        while not stop.is_set():
            try:
                if not subscribed:
                    engine.recover_pending(limit=cfg.clip_count * 2)
                    extraction.subscribe(CONSUMER, admit)
                    subscribed = True
                with spool_lock(cfg):
                    clips = _load_clips(cfg, intake)
                    if any(
                        cast("dict[str, Any]", intake.get(receipt))["state"]
                        in {"queued", "processing", "committing"}
                        for receipt in clips
                    ):
                        run_native(cfg)
                    for receipt, (sample, state) in clips.items():
                        ref = intake.published_audio_ref_id(receipt)
                        if ref is not None:
                            published[cfg.identity(f"feedback:{sample}")] = (sample, ref)
                            if not state["feedback_submitted"]:
                                verify_evidence(cfg, extraction, sample, ref)
                                submit_feedback(cfg, feedback, sample)
                                _write_json(
                                    _clip_marker(cfg, sample), {**state, "feedback_submitted": True}
                                )
                # Only this preview owns extraction in the lane. Refuse to drain
                # existing unrelated runs and keep the stock drain bounded.
                for _ in range(cfg.ticks):
                    if stop.is_set():
                        break
                    page = extraction.query(Query("extraction_run", limit=cfg.clip_count + 1))
                    require(
                        page.next_cursor is None
                        and len(page.items) <= cfg.clip_count
                        and all(
                            row.payload.get("root_feedback_id") in published for row in page.items
                        ),
                        "foreign_extraction_run",
                    )
                    tick(service)
                if not loop:
                    return
            except (ServiceUnavailable, CommitUnknown):
                if not loop:
                    raise
                print('{"status":"storage_not_ready"}', file=sys.stderr)
            stop.wait(cfg.poll_seconds)


def main() -> int:
    if sys.argv[1:2] == ["_recognize"]:
        recognize(sys.argv[2:])
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "once", "loop"):
        commands.add_parser(name)
    for name in ("submit", "status"):
        commands.add_parser(name).add_argument("clip")
    args = parser.parse_args()
    cfg = Settings.read(args.config)
    if args.command == "init":
        initialize(cfg)
    elif args.command in {"submit", "status"}:
        from ear_adapter.recording_intake import RecordingIntake

        sample = cfg.sample(args.clip)
        with spool_lock(cfg):
            intake = RecordingIntake(cfg.native_spool)
            if args.command == "submit":
                enqueue(cfg, intake, sample)
            print(json.dumps(clip_status(cfg, intake, sample)))
        return 0
    else:
        stop = Event()

        def request_stop(*_: Any) -> None:
            stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, request_stop)
        run(cfg, loop=args.command == "loop", stop=stop)
    print(json.dumps({"status": args.command, "lane": cfg.lane}))
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        raise SystemExit(main())
    except Refused as exc:
        print(json.dumps({"status": "refused", "code": str(exc)}), file=sys.stderr)
    except Exception as exc:
        print(json.dumps({"status": "failed", "code": type(exc).__name__}), file=sys.stderr)
    raise SystemExit(1)
