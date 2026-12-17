"""Bounded full-capture recognition. The bundled worker can reuse one private
session per recording. Never forward source paths or scratch descriptors. Only
validated leaf results survive splitting; failed leaves are not silence.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import time
import wave
import weakref
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from threading import Event
from typing import BinaryIO, Literal, TypedDict

from ear_contracts import format_utc
from ear_recording_interface.audio_models import AudioChunk, SpeechSegment

from ear_adapter._audio import FileRef
from ear_adapter.native_channels import CaptureInput
from ear_adapter.native_pipeline import AmbientEvent, ASRResult, SpeakerResult, _asr, _speakers
from ear_adapter.recognition_decode import FFmpegDecoder, RecognitionDecodeError, _duration
from ear_adapter.recognition_process import (
    GenerationAttempt,
    GenerationTrace,
    RecognitionInterruptedError,
    RecognitionProcess,
    RecognitionProcessError,
    _PartialRecognition,
    _RecognitionStages,
    _Staged,
    _WindowFailure,
    _WindowTimeout,
)
from ear_adapter.recognition_session import RecordingSession

_RATE = 16_000
_WINDOW = _RATE * 30
# Bound decoded aggregate results before retention. These are not guarantees
# about storage limits (the wire representation and deployment config differ).
_MAX_REPLY_BYTES = 8 << 20
_MAX_RECORDS = 2_000  # Includes the single audio_ref and derived records.

Failure = Literal["normalization", "partial_chunk", "worker", "deadline", "result_limit", "results"]
ChunkStatus = Literal["unprocessed", "complete", "partial", "failed"]


@dataclass(frozen=True, slots=True)
class ChunkReport:
    chunk_id: str
    first_frame: int
    end_frame: int  # Exclusive; offsets into normalized source, never a padded WAV.
    started_at: datetime
    ended_at: datetime
    status: ChunkStatus = "unprocessed"
    # None means unknown, not zero speech. Missing ECAPA embeddings are degraded,
    # not a coverage gap; native keeps those speakers and their transcripts.
    segments: int | None = None
    missing_voiceprints: int | None = None
    depth: int = 0


@dataclass(frozen=True, slots=True)
class LongRecognitionReport:
    source_media_type: str
    started_at: datetime
    ended_at: datetime
    source_codec: str | None
    normalized_frames: int | None
    chunks: tuple[ChunkReport, ...]
    failure: Failure | None
    attempts: tuple[GenerationAttempt, ...] = ()

    @property
    def gaps(self) -> tuple[tuple[datetime, datetime], ...]:
        """Ranges without verified recognition, including tolerated clock rounding."""
        if not self.chunks:
            return ((self.started_at, self.ended_at),)
        gaps = tuple((c.started_at, c.ended_at) for c in self.chunks if c.status != "complete")
        end = self.chunks[-1].ended_at
        return (*gaps, (end, self.ended_at)) if end < self.ended_at else gaps

    @property
    def degraded(self) -> bool:
        return bool(self.failure or self.gaps or any(c.missing_voiceprints for c in self.chunks))


class LongRecognitionError(RecognitionProcessError):
    """Fixed message with a private coverage report, no worker output or file path."""

    def __init__(self, report: LongRecognitionReport) -> None:
        super().__init__(f"long recognition incomplete: {report.failure}")
        self.report = report


def _windows(frames: int, capture: CaptureInput) -> list[ChunkReport]:
    # Do not pad or discard a tail below the old worker's one-second minimum.
    # Borrow only the frames needed from the preceding window.
    cuts = [*range(0, frames, _WINDOW), frames]
    if len(cuts) > 2 and (tail := cuts[-1] - cuts[-2]) < _RATE:
        cuts[-2] -= _RATE - tail
    source = (
        capture.device_id,
        capture.capture_id,
        capture.record_id,
        capture.group_id,
        format_utc(capture.started_at),
        format_utc(capture.ended_at),
        capture.media_type,
        capture.file_ref.path,
        capture.file_ref.sha256,
        capture.file_ref.size,
    )
    key = hashlib.sha256(json.dumps(source, separators=(",", ":")).encode()).hexdigest()

    def at(frame: int) -> datetime:
        return capture.started_at + _duration(frame)

    return [
        ChunkReport(
            f"chunk_{key}_{lo}",
            lo,
            hi,
            at(lo),
            min(at(hi), capture.ended_at),
        )
        for lo, hi in pairwise(cuts)
    ]


def _window_wav(pcm: BinaryIO, frames: int) -> bytes:
    n = 2 * frames
    samples = pcm.read(n)
    if len(samples) != n:
        raise RecognitionDecodeError("audio normalization rejected")
    with io.BytesIO() as wav:
        with wave.open(wav, "wb") as writer:
            writer.setparams((1, 2, _RATE, frames, "NONE", "not compressed"))
            writer.writeframes(samples)
        return wav.getvalue()


def _split(window: ChunkReport, start: datetime) -> tuple[ChunkReport, ChunkReport]:
    window = replace(window, depth=window.depth + 1)
    mid = (window.first_frame + window.end_frame) // 2
    at = start + _duration(mid)
    prefix = window.chunk_id.rsplit("_", 1)[0]
    return (
        replace(window, end_frame=mid, ended_at=at),
        replace(window, chunk_id=f"{prefix}_{mid}", first_frame=mid, started_at=at),
    )


def _input(pcm: BinaryIO, window: ChunkReport, capture: CaptureInput) -> tuple[bytes, CaptureInput]:
    pcm.seek(2 * window.first_frame)
    part = _window_wav(pcm, window.end_frame - window.first_frame)
    return part, replace(
        capture,
        started_at=window.started_at,
        ended_at=window.ended_at,
        media_type="audio/wav",
        file_ref=FileRef("chunk.wav", hashlib.sha256(part).hexdigest(), len(part)),
    )


class _StageArgs(TypedDict, total=False):
    stage: Literal["speech", "ambient"]


def _scoped_id(scope: str, raw: str) -> str:
    return hashlib.sha256(f"{scope}:{raw}".encode("ascii")).hexdigest()


def _scoped(
    scope: str,
    asr: ASRResult,
    speakers: tuple[SpeakerResult, ...],
    ambient: tuple[AmbientEvent, ...],
) -> tuple[ASRResult, tuple[SpeakerResult, ...], tuple[AmbientEvent, ...]]:
    refs = {s.speech_segment_id: _scoped_id(scope, s.speech_segment_id) for s in asr.segments}
    # The raw model label is preserved as a label, not an identity. In native
    # ingest the unique local speaker identity is (diarization_scope_id, label).
    checked = ASRResult(
        "complete",
        tuple(c.model_copy(update={"audio_chunk_id": scope}) for c in asr.chunks),
        tuple(
            s.model_copy(
                update={
                    "speech_segment_id": refs[s.speech_segment_id],
                    "audio_chunk_id": scope,
                    "diarization_scope_id": scope,
                }
            )
            for s in asr.segments
        ),
    )
    resolutions = []
    for r in speakers:
        embedding = r.embedding
        if embedding is not None and embedding.provenance is not None:
            provenance = dict(embedding.provenance)
            provenance["speech_segment_ids"] = [refs[s] for s in provenance["speech_segment_ids"]]
            embedding = embedding.model_copy(update={"provenance": provenance})
        resolutions.append(
            replace(
                r,
                resolution_id=_scoped_id(scope, r.resolution_id),
                diarization_scope_id=scope,
                evidence_segment_ids=tuple(refs[s] for s in r.evidence_segment_ids),
                embedding=embedding,
            )
        )
    return (
        checked,
        tuple(resolutions),
        tuple(replace(e, audio_event_id=_scoped_id(scope, e.audio_event_id)) for e in ambient),
    )


@dataclass(slots=True)
class _Decoded:
    audio: BinaryIO
    media_type: str
    size: int
    pcm: BinaryIO
    frames: int
    codec: str
    deadline: float
    used: bool = False


class ChunkedRecognitionProvider(_RecognitionStages):
    """Up to 31 minutes, bounded retries and one storage batch.

    ``timeout`` bounds normalization and model work together (seconds, default
    7200); each child is still limited by its own transport timeout. OS process
    creation, regular-file I/O, and job teardown need operator-side hard limits.
    ``scratch_dir`` optionally selects a trusted absolute private disk directory;
    otherwise Python uses the system temporary directory for unnamed files.
    """

    def __init__(
        self,
        process: RecognitionProcess,
        decoder: FFmpegDecoder,
        *,
        timeout: float = 7200,
        scratch_dir: str | None = None,
        resident: bool = False,
        split_threshold: float | None = None,
        generation: tuple[bool, int, int] | None = None,
        stage: Literal["speech", "ambient"] | None = None,
        parallel_windows: int = 1,
        stopping: Callable[[], bool] | None = None,
    ) -> None:
        if type(timeout) not in (int, float) or not 0 < timeout <= 14_400:
            raise ValueError("invalid long recognition timeout")
        if scratch_dir is not None and (not os.path.isabs(scratch_dir) or "\0" in scratch_dir):
            raise ValueError("invalid long recognition scratch directory")
        if (
            type(resident) is not bool
            or type(parallel_windows) is not int
            or not 1 <= parallel_windows <= 16
            or (stopping is not None and not callable(stopping))
            or (
                split_threshold is not None
                and (type(split_threshold) not in (int, float) or not 1 <= split_threshold <= 30)
            )
        ):
            raise ValueError("invalid recording window policy")
        self._generation = generation
        self._stage_name: Literal["speech", "ambient"] | None = stage
        self._resident = resident
        self._parallel_windows = parallel_windows
        self._stopping = stopping
        self._split_frames = None if split_threshold is None else split_threshold * _RATE
        super().__init__()
        self._process = process
        self._decoder = decoder
        self._timeout = timeout
        self._scratch_dir = scratch_dir
        self.last_report: LongRecognitionReport | None = None
        self._decoded: _Decoded | None = None

    @contextmanager
    def decoded_duration(
        self, audio: BinaryIO, *, media_type: str, size: int
    ) -> Iterator[timedelta]:
        """Decode once, then recognize against this media duration within the scope.

        Bind PCM to this borrowed stream and the derived duration. Do not stage it
        across retries, job exits, or failed capture construction.
        """
        if self._decoded is not None:
            raise RecognitionDecodeError("audio normalization stage mismatch")
        self._pending = None
        self.last_report = None
        deadline = time.monotonic() + self._timeout
        with tempfile.TemporaryFile(dir=self._scratch_dir) as pcm:
            frames, codec = self._decoder._long_pcm(
                audio,
                pcm,
                media_type=media_type,
                size=size,
                span=None,
                deadline=deadline,
                scratch_dir=self._scratch_dir,
            )
            self._decoded = _Decoded(audio, media_type, size, pcm, frames, codec, deadline)
            try:
                yield _duration(frames)
            finally:
                self._decoded = None
                self._pending = None

    def asr(self, audio: BinaryIO, capture: CaptureInput) -> ASRResult:
        self._pending = None
        self.last_report = None
        stream = weakref.ref(audio, self._discard)
        decoded = self._decoded
        deadline = time.monotonic() + self._timeout if decoded is None else decoded.deadline
        windows: list[ChunkReport] = []
        chunks: list[AudioChunk] = []
        segments: list[SpeechSegment] = []
        speakers: list[SpeakerResult] = []
        ambient: list[AmbientEvent] = []
        frames = codec = None
        failure: Failure | None = "normalization"
        trace = GenerationTrace(self._generation) if self._generation is not None else None
        nbytes, nrecords = 0, 1
        try:
            span = capture.ended_at - capture.started_at
            with ExitStack() as stack:
                if decoded is None:
                    pcm = stack.enter_context(tempfile.TemporaryFile(dir=self._scratch_dir))
                    frames, codec = self._decoder._long_pcm(
                        audio,
                        pcm,
                        media_type=capture.media_type,
                        size=capture.file_ref.size,
                        span=span,
                        deadline=deadline,
                        scratch_dir=self._scratch_dir,
                    )
                else:
                    if (
                        decoded.used
                        or decoded.audio is not audio
                        or audio.closed
                        or audio.tell() != 0
                        or decoded.media_type != capture.media_type
                        or decoded.size != capture.file_ref.size
                        or _duration(decoded.frames) != span
                    ):
                        raise RecognitionDecodeError("audio normalization stage mismatch")
                    decoded.used = True
                    pcm, frames, codec = decoded.pcm, decoded.frames, decoded.codec
                windows = _windows(frames, capture)
                queue = deque(windows)
                leaves = {w.first_frame: w for w in windows}
                verified: dict[
                    int, tuple[ASRResult, tuple[SpeakerResult, ...], tuple[AmbientEvent, ...]]
                ] = {}
                session_stack = stack.enter_context(ExitStack())
                session = None
                stage_args: _StageArgs = {"stage": self._stage_name} if self._stage_name else {}
                failure = None
                if self._parallel_windows > 1:
                    failure, nbytes, nrecords = self._run_parallel_windows(
                        pcm,
                        capture,
                        queue,
                        leaves,
                        verified,
                        deadline=deadline,
                        trace=trace,
                        stage_args=stage_args,
                        nbytes=nbytes,
                        nrecords=nrecords,
                    )
                while self._parallel_windows == 1 and queue:
                    if self._stopping is not None and self._stopping():
                        raise RecognitionInterruptedError("recognition worker stopped")
                    if time.monotonic() >= deadline:
                        failure = "deadline"
                        break
                    window = queue[0]
                    first = window.first_frame
                    length = window.end_frame - first
                    can_split = self._split_frames is not None and length >= self._split_frames
                    if trace:
                        trace.begin(length, window.depth, can_split)
                    try:
                        if self._resident:
                            if session is None:
                                session = RecordingSession(
                                    self._process,
                                    session_stack,
                                    deadline,
                                    trace,
                                    stage=self._stage_name,
                                    stopping=self._stopping,
                                )
                            while len(session.pending) < min(2, len(queue)):
                                session.submit(*_input(pcm, queue[len(session.pending)], capture))
                            a, s, e, size = session.receive()
                        else:
                            part, descriptor = _input(pcm, window, capture)
                            with io.BytesIO(part) as wav:
                                a, s, e, size = self._process._recognize(
                                    wav,
                                    descriptor,
                                    deadline=deadline,
                                    trace=trace,
                                    **stage_args,
                                )
                    except _WindowFailure as exc:
                        queue.popleft()
                        if isinstance(exc, _WindowTimeout):
                            # A queued lookahead stays in the deque. Discard the old
                            # pipes so a late reply cannot be applied to another span.
                            session_stack.close()
                            session = None
                            if trace:
                                trace.timeout()
                            if time.monotonic() >= deadline:
                                leaves[first] = replace(window, status="failed")
                                failure = "deadline"
                                break
                        partial = isinstance(exc, _PartialRecognition)
                        if can_split:
                            left, right = _split(window, capture.started_at)
                            leaves[first], leaves[right.first_frame] = left, right
                            # Leave the lookahead in place. Finish the original pass
                            # before retrying, then assemble by absolute frame, not arrival.
                            queue.extend((left, right))
                            continue
                        leaves[first] = replace(window, status="partial" if partial else "failed")
                        if self._split_frames is not None:
                            continue
                        failure = "partial_chunk" if partial else "worker"
                        break
                    except RecognitionInterruptedError:
                        raise
                    except RecognitionProcessError:
                        if self._stopping is not None and self._stopping():
                            raise RecognitionInterruptedError(
                                "recognition worker stopped"
                            ) from None
                        leaves[first] = replace(window, status="failed")
                        failure = "deadline" if time.monotonic() >= deadline else "worker"
                        break
                    queue.popleft()
                    missing = sum(r.embedding is None for r in s)
                    leaves[first] = replace(
                        window,
                        status="complete",
                        segments=len(a.segments),
                        missing_voiceprints=missing,
                    )
                    nbytes += size
                    nrecords += len(a.segments) + 2 * len(s) - missing + len(e)
                    if nbytes > _MAX_REPLY_BYTES or nrecords > _MAX_RECORDS:
                        failure = "result_limit"
                        break
                    verified[first] = _scoped(window.chunk_id, a, s, e)
                windows = [leaves[k] for k in sorted(leaves)]
                if failure is None and session is not None:
                    session.finish()
                if failure is None and not verified:
                    failure = (
                        "partial_chunk" if any(w.status == "partial" for w in windows) else "worker"
                    )
                for key in sorted(verified):
                    a, s, e = verified[key]
                    chunks.extend(a.chunks)
                    segments.extend(a.segments)
                    speakers.extend(s)
                    ambient.extend(e)
        except RecognitionInterruptedError:
            raise
        except RecognitionProcessError:
            failure = "deadline" if time.monotonic() >= deadline else "worker"
        except (RecognitionDecodeError, OSError):
            failure = "deadline" if time.monotonic() >= deadline else "normalization"

        if failure is None:
            try:
                gaps = tuple((w.started_at, w.ended_at) for w in windows if w.status != "complete")
                result, _ = _asr(
                    ASRResult(
                        "partial" if gaps else "complete", tuple(chunks), tuple(segments), gaps
                    ),
                    capture,
                    allow_gaps=True,
                )
                checked = _speakers(tuple(speakers), result)  # Includes cross-window vector space.
            except ValueError:
                failure = "results"
            else:
                if time.monotonic() < deadline:
                    self._pending = _Staged(
                        stream,
                        capture,
                        result if result.segments else None,
                        checked,
                        tuple(ambient),
                    )
                    self.last_report = self._report(capture, frames, codec, windows, None, trace)
                    return result
                failure = "deadline"
        self.last_report = self._report(capture, frames, codec, windows, failure, trace)
        raise LongRecognitionError(self.last_report)

    def _run_parallel_windows(
        self,
        pcm: BinaryIO,
        capture: CaptureInput,
        queue: deque[ChunkReport],
        leaves: dict[int, ChunkReport],
        verified: dict[int, tuple[ASRResult, tuple[SpeakerResult, ...], tuple[AmbientEvent, ...]]],
        *,
        deadline: float,
        trace: GenerationTrace | None,
        stage_args: _StageArgs,
        nbytes: int,
        nrecords: int,
    ) -> tuple[Failure | None, int, int]:
        cancel = Event()
        inflight: deque[
            tuple[
                ChunkReport,
                bool,
                GenerationTrace | None,
                Future[tuple[ASRResult, tuple[SpeakerResult, ...], tuple[AmbientEvent, ...], int]]
                | Exception,
            ]
        ] = deque()
        failure: Failure | None = None
        worker_count = min(self._parallel_windows, max(1, len(queue)))
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            try:
                while queue or inflight:
                    if self._stopping is not None and self._stopping():
                        raise RecognitionInterruptedError("recognition worker stopped")
                    if time.monotonic() >= deadline:
                        failure = "deadline"
                        break
                    while (
                        queue
                        and len(inflight) < self._parallel_windows
                        and time.monotonic() < deadline
                        and not (self._stopping is not None and self._stopping())
                    ):
                        win = queue.popleft()
                        length = win.end_frame - win.first_frame
                        can_split = self._split_frames is not None and length >= self._split_frames
                        win_trace = (
                            GenerationTrace(self._generation)
                            if self._generation is not None
                            else None
                        )
                        if win_trace is not None:
                            win_trace.begin(length, win.depth, can_split)
                        try:
                            part, descriptor = _input(pcm, win, capture)
                        except (RecognitionDecodeError, OSError) as prep_exc:
                            inflight.append((win, can_split, win_trace, prep_exc))
                            break

                        def _call(
                            raw_wav: bytes = part,
                            desc: CaptureInput = descriptor,
                            local_trace: GenerationTrace | None = win_trace,
                        ) -> tuple[
                            ASRResult,
                            tuple[SpeakerResult, ...],
                            tuple[AmbientEvent, ...],
                            int,
                        ]:
                            if self._stopping is not None and self._stopping():
                                raise RecognitionInterruptedError("recognition worker stopped")
                            if not self._resident:
                                with io.BytesIO(raw_wav) as wav:
                                    return self._process._recognize(
                                        wav,
                                        desc,
                                        deadline=deadline,
                                        trace=local_trace,
                                        cancel=cancel,
                                        **stage_args,
                                    )
                            if cancel.is_set():
                                raise _WindowTimeout("recognition worker timed out")
                            # Release the pooled broker slot after each window so concurrent
                            # recordings never deadlock holding partial slots. Gracefully close
                            # stdin on complete semantic failures (e.g. partial/invalid_output)
                            # so the broker returns the warmed resident worker to idle instead
                            # of retiring it on unexpected client disconnect.
                            with ExitStack() as w_stack:
                                sess = RecordingSession(
                                    self._process,
                                    w_stack,
                                    deadline,
                                    local_trace,
                                    stage=self._stage_name,
                                    cancel=cancel,
                                    stopping=self._stopping,
                                )
                                sess.submit(raw_wav, desc)
                                try:
                                    out = sess.receive()
                                except _WindowFailure as exc:
                                    if (
                                        not isinstance(exc, _WindowTimeout)
                                        and not sess.pending
                                        and not sess.buffer
                                    ):
                                        try:
                                            sess.finish()
                                        except RecognitionInterruptedError:
                                            raise
                                        except (RecognitionProcessError, OSError):
                                            pass
                                    raise
                                sess.finish()
                                return out

                        inflight.append((win, can_split, win_trace, executor.submit(_call)))

                    if not inflight:
                        if self._stopping is not None and self._stopping():
                            raise RecognitionInterruptedError("recognition worker stopped")
                        failure = "deadline"
                        break

                    window, can_split, win_trace, entry = inflight.popleft()
                    if isinstance(entry, Exception):
                        raise entry
                    first = window.first_frame
                    try:
                        a, s, e, size = entry.result()
                    except _WindowFailure as exc:
                        if isinstance(exc, _WindowTimeout):
                            if win_trace is not None:
                                win_trace.timeout()
                            if trace is not None and win_trace is not None:
                                trace.attempts.extend(win_trace.attempts)
                            if time.monotonic() >= deadline:
                                leaves[first] = replace(window, status="failed")
                                failure = "deadline"
                                break
                        elif trace is not None and win_trace is not None:
                            trace.attempts.extend(win_trace.attempts)
                        partial = isinstance(exc, _PartialRecognition)
                        if can_split:
                            left, right = _split(window, capture.started_at)
                            leaves[first], leaves[right.first_frame] = left, right
                            queue.extend((left, right))
                            continue
                        leaves[first] = replace(window, status="partial" if partial else "failed")
                        if self._split_frames is not None:
                            continue
                        failure = "partial_chunk" if partial else "worker"
                        break
                    except RecognitionInterruptedError:
                        raise
                    except RecognitionProcessError:
                        if self._stopping is not None and self._stopping():
                            raise RecognitionInterruptedError(
                                "recognition worker stopped"
                            ) from None
                        leaves[first] = replace(window, status="failed")
                        failure = "deadline" if time.monotonic() >= deadline else "worker"
                        break

                    if trace is not None and win_trace is not None:
                        trace.attempts.extend(win_trace.attempts)
                    missing = sum(r.embedding is None for r in s)
                    leaves[first] = replace(
                        window,
                        status="complete",
                        segments=len(a.segments),
                        missing_voiceprints=missing,
                    )
                    nbytes += size
                    nrecords += len(a.segments) + 2 * len(s) - missing + len(e)
                    if nbytes > _MAX_REPLY_BYTES or nrecords > _MAX_RECORDS:
                        failure = "result_limit"
                        break
                    verified[first] = _scoped(window.chunk_id, a, s, e)
            finally:
                cancel.set()
                while inflight:
                    _, _, _, pending_entry = inflight.pop()
                    if not isinstance(pending_entry, Exception):
                        pending_entry.cancel()
        return failure, nbytes, nrecords

    @staticmethod
    def _report(
        capture: CaptureInput,
        frames: int | None,
        codec: str | None,
        windows: list[ChunkReport],
        failure: Failure | None,
        trace: GenerationTrace | None,
    ) -> LongRecognitionReport:
        return LongRecognitionReport(
            capture.media_type,
            capture.started_at,
            capture.ended_at,
            codec,
            frames,
            tuple(windows),
            failure,
            tuple(trace.attempts) if trace else (),
        )
