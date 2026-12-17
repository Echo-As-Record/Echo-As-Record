"""Private, bounded full-duplex transport for one bundled recording only."""

from __future__ import annotations

import io
import os
import selectors
import tempfile
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from datetime import datetime
from threading import Event
from typing import Literal

from ear_contracts import format_utc
from ear_recording_contracts.native_audio import NPU_PLACEMENT

from ear_adapter.native_channels import CaptureInput
from ear_adapter.native_pipeline import AmbientEvent, ASRResult, SpeakerResult
from ear_adapter.recognition_process import (
    _BLOCK,
    _MAX_JSON,
    GenerationTrace,
    RecognitionInterruptedError,
    RecognitionProcess,
    RecognitionProcessError,
    _cleanup,
    _read_wav,
    _result,
    _spawn,
    _WindowTimeout,
)


class RecordingSession:
    """Queue one lookahead. Never block writing it while the first reply fills stdout."""

    def __init__(
        self,
        process: RecognitionProcess,
        stack: ExitStack,
        deadline: float,
        trace: GenerationTrace | None = None,
        *,
        stage: Literal["speech", "ambient"] | None = None,
        cancel: Event | None = None,
        stopping: Callable[[], bool] | None = None,
    ):
        self.trace = trace
        self.stage: Literal["speech", "ambient"] | None = stage
        self.cancel = cancel
        self.stopping = stopping
        command = process._command
        if (
            process._scratch is None
            or len(command) < 3
            or command[-2] != "--ear-placement"
            or stage == "ambient"
            or command[-1] not in ("cpu-cpu-cpu", "cuda-cpu-cpu", NPU_PLACEMENT)
        ):
            raise RecognitionProcessError("invalid recording session")
        self.npu = command[-1] == NPU_PLACEMENT
        self.deadline = deadline
        self.timeout = process._timeout
        cwd = stack.enter_context(tempfile.TemporaryDirectory(dir=process._scratch))
        self.child = child = _spawn(
            (
                *command[:-2],
                "--session",
                command[-1],
                *(("--ear-stage", stage) if stage else ()),
                *((trace.argument,) if trace else ()),
            ),
            cwd,
        )
        stack.callback(_cleanup, child)
        assert child.stdout and child.stdin
        self.reader = child.stdout.fileno()
        self.writer = child.stdin.fileno()
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)
        self.outgoing: deque[memoryview] = deque()
        self.pending: deque[tuple[CaptureInput, datetime, bool]] = deque()
        self.buffer = bytearray()

    def submit(self, part: bytes, capture: CaptureInput) -> None:
        if len(self.pending) >= 2:
            raise RecognitionProcessError("recording session full")
        wav, end, silent = _read_wav(io.BytesIO(part), capture, subwindow=True)
        header = f"{format_utc(capture.started_at)} {format_utc(capture.ended_at)} {len(wav)}\n"
        self.outgoing.append(memoryview(header.encode("ascii") + wav))
        self.pending.append((capture, end, silent))

    def _line(self) -> bytearray:
        deadline = min(self.deadline, time.monotonic() + self.timeout)
        with selectors.DefaultSelector() as selector:
            selector.register(self.reader, selectors.EVENT_READ)
            if self.outgoing:
                selector.register(self.writer, selectors.EVENT_WRITE)
            scan = 0
            while True:
                stop = self.buffer.find(b"\n", scan)
                if stop >= 0:
                    if len(self.outgoing) >= len(self.pending):
                        raise RecognitionProcessError("unexpected recording reply")
                    line = self.buffer[:stop]
                    del self.buffer[: stop + 1]
                    return line
                scan = len(self.buffer)
                if scan > _MAX_JSON:
                    raise RecognitionProcessError("recognition worker output limit")
                if self.stopping is not None and self.stopping():
                    raise RecognitionInterruptedError("recognition worker stopped")
                if self.cancel is not None and self.cancel.is_set():
                    raise _WindowTimeout("recognition worker timed out")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _WindowTimeout("recognition worker timed out")
                wait = (
                    min(remaining, 0.05)
                    if (self.cancel is not None or self.stopping is not None)
                    else remaining
                )
                for key, _ in selector.select(wait):
                    try:
                        if key.fd == self.reader:
                            data = os.read(self.reader, min(_BLOCK, _MAX_JSON + 1 - scan))
                            if not data:
                                raise RecognitionProcessError("recording session closed")
                            self.buffer.extend(data)
                        else:
                            view = self.outgoing[0]
                            sent = os.write(self.writer, view[:_BLOCK])
                            if sent == len(view):
                                self.outgoing.popleft()
                                if not self.outgoing:
                                    selector.unregister(self.writer)
                            else:
                                self.outgoing[0] = view[sent:]
                    except BlockingIOError:
                        continue

    def receive(self) -> tuple[ASRResult, tuple[SpeakerResult, ...], tuple[AmbientEvent, ...], int]:
        try:
            raw = self._line()
            capture, end, silent = self.pending.popleft()
            return (
                *_result(
                    raw,
                    capture,
                    end,
                    silent,
                    self.trace,
                    session=True,
                    stage=self.stage,
                    npu=self.npu,
                ),
                len(raw),
            )
        except (ValueError, TypeError, OverflowError, OSError):
            pass
        raise RecognitionProcessError("recording session reply rejected")

    def finish(self) -> None:
        # Do not reap the leader: _cleanup must signal the group before PID reuse.
        assert self.child.stdin
        self.child.stdin.close()
        deadline = min(self.deadline, time.monotonic() + self.timeout)
        if self.pending or self.buffer:
            raise RecognitionProcessError("unexpected recording reply")
        with selectors.DefaultSelector() as selector:
            pidfd = os.pidfd_open(self.child.pid)
            try:
                selector.register(pidfd, selectors.EVENT_READ)
                selector.register(self.reader, selectors.EVENT_READ)
                while (remaining := deadline - time.monotonic()) > 0:
                    if self.stopping is not None and self.stopping():
                        raise RecognitionInterruptedError("recognition worker stopped")
                    if self.cancel is not None and self.cancel.is_set():
                        raise _WindowTimeout("recognition worker timed out")
                    wait = (
                        min(remaining, 0.05)
                        if (self.cancel is not None or self.stopping is not None)
                        else remaining
                    )
                    for key, _ in selector.select(wait):
                        if key.fd == pidfd:
                            status = os.waitid(os.P_PID, self.child.pid, os.WEXITED | os.WNOWAIT)
                            if (
                                status
                                and status.si_code == os.CLD_EXITED
                                and not status.si_status
                                and os.read(self.reader, 1) == b""
                            ):
                                return
                            raise RecognitionProcessError("invalid recording session exit")
                        if os.read(self.reader, 1):
                            raise RecognitionProcessError("unexpected recording reply")
                        selector.unregister(self.reader)
            finally:
                os.close(pidfd)
        raise RecognitionProcessError("recording session timed out")
