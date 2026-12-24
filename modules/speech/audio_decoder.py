"""Bounded, offline normalization. The caller owns the verified input spool and the clock origin."""

import asyncio
import hashlib
import os
import selectors
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from typing import IO

if __package__:
    from .audio_container import Track, aac_track, mp4_boxes, wav_track
    from .audio_layout import MAX_INPUT, RATE, duration, ranges
else:  # Tenon 独立交付包保留原有扁平布局。
    from audio_container import Track, aac_track, mp4_boxes, wav_track
    from audio_layout import MAX_INPUT, RATE, duration, ranges

BUDGET = 35.0
PROBE_LIMIT = 16 << 20
BLOCK = 64 << 10
_FLAGS = ("-hide_banner", "-loglevel", "error", "-max_alloc", "16777216")
_FIELDS = (
    "stream=codec_name,profile,codec_type,channels,sample_rate,time_base,start_pts,duration_ts"
    ":packet=pts,duration,pos,size:packet_side_data=side_data_type,skip_samples,discard_padding"
)


class InvalidAudio(ValueError):
    """Public errors must not carry subprocess text or paths."""


@dataclass(frozen=True)
class Tools:
    ffmpeg: Path
    ffprobe: Path

    def pin(self) -> dict[str, str]:
        pins: dict[str, str] = {}
        for name, path in [("ffmpeg", self.ffmpeg), ("ffprobe", self.ffprobe)]:
            info = path.lstat()
            if (
                not path.is_absolute()
                or path.resolve() != path
                or path.name != name
                or not stat.S_ISREG(info.st_mode)
                or not os.access(path, os.X_OK)
                or info.st_mode & 0o022
            ):
                raise ValueError("invalid decoder installation")
            with path.open("rb") as f:
                pins[name] = hashlib.file_digest(f, "sha256").hexdigest()
            pins[name + "_path"] = str(path)
        return pins

    def verify(self, pins: dict[str, str]) -> None:
        if self.pin() != pins:
            raise ValueError("decoder identity changed")
        for path in (self.ffmpeg, self.ffprobe):
            protocols = subprocess.check_output(
                [path, "-hide_banner", "-protocols"],
                env={},
                cwd="/",
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            if (
                protocols.split()
                != b"Supported file protocols: Input: fd pipe Output: fd pipe".split()
            ):
                raise ValueError("requires an fd/pipe only build")


@dataclass(frozen=True)
class Segment:
    first_frame: int
    after_frame: int
    pcm_s16le: bytes


def _check(stop: Event, deadline: float) -> None:
    if stop.is_set() or time.monotonic() >= deadline:
        raise TimeoutError("decoder interrupted")


def _pipe(
    tool: Path,
    args: tuple[str, ...],
    source: IO[bytes],
    stop: Event,
    deadline: float,
    limit: int,
    sink: IO[bytes] | None = None,
) -> tuple[bytearray, int]:
    _check(stop, deadline)
    source.seek(0)
    launcher = Path(__file__).resolve().with_name("audio_child.py")
    # Keep the decoder in the Tenon module's group. No shell, filename, credential,
    # writable input descriptor, extra inherited FD or public stderr.
    child = subprocess.Popen(
        [sys.executable, "-IBS", str(launcher), str(tool), *_FLAGS, *args],
        stdin=source,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env={},
        cwd="/",
    )
    data = bytearray()
    n = 0
    try:
        assert child.stdout is not None
        with child.stdout as out, selectors.DefaultSelector() as sel:
            sel.register(out, selectors.EVENT_READ)
            while True:
                _check(stop, deadline)
                if not sel.select(0.05):
                    continue
                part = os.read(out.fileno(), min(BLOCK, limit - n + 1))
                if not part:
                    break
                if n + len(part) > limit:
                    raise InvalidAudio("output over budget")
                n += len(part)
                if sink is None:
                    data.extend(part)
                elif sink.write(part) != len(part):
                    raise OSError("short scratch write")
        while child.poll() is None:
            _check(stop, deadline)
            stop.wait(0.01)
        if child.returncode != 0:
            if child.returncode < 0:
                raise RuntimeError("decoder terminated")
            raise InvalidAudio("decoder rejected input")
        return data, n
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()


def _input(kind: str) -> tuple[str, ...]:
    base = (
        "-threads",
        "1",
        "-protocol_whitelist",
        "fd",
        "-format_whitelist",
        kind,
        "-max_streams",
        "1",
        "-err_detect",
        "explode",
        "-f",
        kind,
    )
    if kind == "mov":
        return (
            *base,
            "-enable_drefs",
            "0",
            "-use_absolute_path",
            "0",
            "-codec_whitelist",
            "aac",
        )
    return (*base, "-codec_whitelist", "pcm_s16le")


def _inspect(
    tools: Tools, src: IO[bytes], size: int, media: str, stop: Event, deadline: float
) -> Track:
    if not 0 < size <= MAX_INPUT or os.fstat(src.fileno()).st_size != size:
        raise InvalidAudio("invalid source size")
    try:
        if media == "audio/wav":
            return wav_track(src, size)
        if media != "audio/mp4":
            raise InvalidAudio("unknown media")
        boxes = mp4_boxes(src, size)
        reply, _ = _pipe(
            tools.ffprobe,
            (*_input("mov"), "-show_entries", _FIELDS, "-of", "json=compact=1", "fd:"),
            src,
            stop,
            deadline,
            PROBE_LIMIT,
        )
        return aac_track(reply, src, boxes)
    except (
        ValueError,
        TypeError,
        IndexError,
        AttributeError,
        KeyError,
        OverflowError,
        struct.error,
        RecursionError,
    ):
        raise InvalidAudio("invalid track") from None


def decode(
    tools: Tools,
    spool: IO[bytes],
    media: str,
    size: int,
    scratch: Path,
    stop: Event,
    consume: Callable[[Segment], None],
    *,
    budget: float = BUDGET,
    clock: tuple[timedelta, timedelta] | None = None,
) -> int:
    """Deliver validated PCM in order, without retaining PCM after the attempt.

    `consume` is internal, bounded and side-effect free. Never publish a partial list.
    """
    deadline = time.monotonic() + budget
    spool.flush()
    with (
        open(f"/proc/self/fd/{spool.fileno()}", "rb", buffering=0) as src,
        TemporaryFile(dir=scratch) as pcm,
    ):
        track = _inspect(tools, src, size, media, stop, deadline)
        if clock is not None:
            span, tolerance = clock
            if abs(duration(track.frames) - span) > tolerance:
                raise InvalidAudio("capture clock mismatch")
        kind = "mov" if media == "audio/mp4" else "wav"
        args = (
            "-nostdin",
            "-xerror",
            "-filter_threads",
            "1",
            *_input(kind),
            "-c:a",
            track.codec,
            "-i",
            "fd:",
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-c:a",
            "pcm_s16le",
            "-threads:a",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        )
        _, n = _pipe(
            tools.ffmpeg, args, src, stop, deadline, 2 * track.full_frames, pcm
        )
        if n not in (2 * track.frames, 2 * track.full_frames):
            raise InvalidAudio("timeline mismatch")
        # Only a packet-table-justified AAC suffix may be discarded. Never synthesize missing frames.
        pcm.truncate(2 * track.frames)
        pcm.seek(0)
        for first, after in ranges(track.frames):
            _check(stop, deadline)
            data = pcm.read(2 * (after - first))
            if len(data) != 2 * (after - first):
                raise OSError("incomplete PCM")
            consume(Segment(first, after, data))
        _check(stop, deadline)
        return track.frames


async def decode_async(
    tools: Tools,
    spool: IO[bytes],
    media: str,
    size: int,
    scratch: Path,
    consume: Callable[[Segment], None],
    clock: tuple[timedelta, timedelta],
) -> int:
    stop = Event()
    job = asyncio.create_task(
        asyncio.to_thread(
            decode, tools, spool, media, size, scratch, stop, consume, clock=clock
        )
    )
    # wait 不向线程任务传播取消。即使宿主关闭和任务撤权同时到达，也先回收
    # 子进程并消费线程结果，不能提前关闭仍在使用的匿名输入。
    cancelled = False
    while not job.done():
        try:
            await asyncio.wait((job,))
        except asyncio.CancelledError:
            cancelled = True
            stop.set()
    if cancelled:
        if not job.cancelled():
            job.exception()
        raise asyncio.CancelledError
    return job.result()
