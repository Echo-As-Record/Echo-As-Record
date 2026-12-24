"""离线解码和窗口边界。真实受限 FFmpeg 的完整验证另见 tests/integration/audio.py。"""

import asyncio
import io
import json
import sys
import time
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event
from unittest import IsolatedAsyncioTestCase, TestCase

from modules.speech.audio_container import aac_track, mp4_boxes, wav_track
from modules.speech.audio_decoder import InvalidAudio, Tools, decode, decode_async
from modules.speech.audio_layout import (
    MAX_INPUT,
    MAX_SECONDS,
    RATE,
    STEP,
    duration,
    ranges,
)
from src.tenon_rpc import Frame
from tests.integration.audio import tone


class LayoutTests(TestCase):
    def test_contiguous_limits_and_short_tail(self) -> None:
        for n in (RATE - 1, 0, -1, MAX_SECONDS * RATE + 1, True):
            with self.assertRaises(ValueError):
                ranges(n)
        for n in (
            RATE,
            STEP - 1,
            STEP,
            STEP + 1,
            STEP + RATE,
            STEP * 2 + 1,
            MAX_SECONDS * RATE,
        ):
            cuts = ranges(n)
            self.assertEqual(cuts[0][0], 0)
            self.assertEqual(cuts[-1][1], n)
            self.assertTrue(all(RATE <= hi - lo <= STEP for lo, hi in cuts))
            self.assertEqual(sum(hi - lo for lo, hi in cuts), n)
            self.assertEqual([hi for _, hi in cuts[:-1]], [lo for lo, _ in cuts[1:]])
        self.assertEqual(
            ranges(STEP + 1), [(0, STEP + 1 - RATE), (STEP + 1 - RATE, STEP + 1)]
        )

    def test_frame_duration_rounds_to_nearest_even_microsecond(self) -> None:
        self.assertEqual(duration(1), timedelta(microseconds=62))
        self.assertEqual(duration(3), timedelta(microseconds=188))

    def test_wav_extent_and_forged_lengths(self) -> None:
        valid = tone(RATE)
        self.assertEqual(wav_track(io.BytesIO(valid), len(valid)).frames, RATE)
        for raw in [
            valid[:-1],
            valid + b"x",
            valid[:20] + b"\x03\x00" + valid[22:],
            tone(RATE - 1),
            tone(RATE, channels=3),
            tone(8000, 8000),
        ]:
            with self.assertRaises(ValueError):
                wav_track(io.BytesIO(raw), len(raw))

    def test_mp4_requires_unique_local_extents(self) -> None:
        def box(kind: bytes) -> bytes:
            return (16).to_bytes(4, "big") + kind + bytes(8)

        data = box(b"ftyp") + box(b"mdat") + box(b"moov")
        self.assertEqual(mp4_boxes(io.BytesIO(data), len(data)), ((24, 32), (40, 48)))
        for value in (
            data[:-1],
            data + box(b"moof"),
            data + box(b"mdat"),
            box(b"mdat") + data,
        ):
            with self.assertRaises(ValueError):
                mp4_boxes(io.BytesIO(value), len(value))

    def test_aac_packet_sequence_and_padding(self) -> None:
        stream = {
            "codec_type": "audio",
            "codec_name": "aac",
            "profile": "LC",
            "channels": 1,
            "start_pts": 0,
            "sample_rate": "16000",
            "time_base": "1/16000",
            "duration_ts": RATE,
        }
        packets: list[Frame] = [
            {
                "pos": str(i),
                "size": "1",
                "pts": i * 1024,
                "duration": min(1024, RATE - i * 1024),
            }
            for i in range(16)
        ]

        def track(s: Frame, ps: list[Frame]):
            return aac_track(
                bytearray(json.dumps({"streams": [s], "packets": ps}).encode()),
                io.BytesIO(),
                ((0, 16), (0, 0)),
            )

        self.assertEqual(track(stream, packets).full_frames, 16384)
        for bad in [
            {"codec_name": "alac"},
            {"channels": 3},
            {"duration_ts": 15999},
            {"profile": "HE-AAC"},
            {"time_base": "1/8000"},
        ]:
            with self.assertRaises(ValueError):
                track(stream | bad, packets)
        for wrong in [
            {"pos": "3"},
            {"pts": 8},
            {"duration": 500},
            {"side_data_list": [{"side_data_type": "unsupported"}]},
        ]:
            with self.assertRaises(ValueError):
                track(stream, [packets[0] | wrong, *packets[1:]])


class ChildTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(TemporaryDirectory(dir="/var/tmp")))
        self.tools = Tools(self.base / "ffmpeg", self.base / "ffprobe")
        self.input = self.enterContext(TemporaryFile(dir=self.base))
        body = tone(RATE)
        self.size = len(body)
        self.input.write(body)

    def stub(self, code: str) -> None:
        self.tools.ffmpeg.write_text(
            f"#!{sys.executable} -IS\nimport os,sys,time,resource\n" + code
        )
        self.tools.ffmpeg.chmod(0o700)

    def test_only_readonly_fd_bounded_clean_child(self) -> None:
        self.stub("""import fcntl
assert fcntl.fcntl(0,fcntl.F_GETFL)&os.O_ACCMODE==os.O_RDONLY
assert 'HOME' not in os.environ and 'PATH' not in os.environ
assert resource.getrlimit(resource.RLIMIT_FSIZE)[0]==0
assert resource.getrlimit(resource.RLIMIT_AS)[0]<=512<<20
assert resource.getrlimit(resource.RLIMIT_CPU)[0]<=25
assert os.getcwd()=='/' and os.read(0,4)==b'RIFF'
sys.stdout.buffer.write(bytes(32000))""")
        self.assertEqual(
            decode(
                self.tools,
                self.input,
                "audio/wav",
                self.size,
                self.base,
                Event(),
                lambda _: None,
            ),
            RATE,
        )

    def test_reject_short_overrun_and_late_nonzero_exit(self) -> None:
        for n, exit_code in ((31998, 0), (32001, 0), (32000, 2)):
            self.stub(f"sys.stdout.buffer.write(bytes({n}));sys.exit({exit_code})")
            with self.assertRaises(InvalidAudio):
                decode(
                    self.tools,
                    self.input,
                    "audio/wav",
                    self.size,
                    self.base,
                    Event(),
                    lambda _: self.fail("partial publication"),
                )

    def test_reject_time_and_input_before_exec(self) -> None:
        for size in (MAX_INPUT + 1, self.size - 1, self.size):
            with self.assertRaises(InvalidAudio):
                decode(
                    self.tools,
                    self.input,
                    "audio/wav",
                    size,
                    self.base,
                    Event(),
                    lambda _: self.fail(),
                    clock=(timedelta(seconds=2), timedelta(milliseconds=1)),
                )

    def test_timeout_reaps_worker(self) -> None:
        self.stub("time.sleep(15)")
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            decode(
                self.tools,
                self.input,
                "audio/wav",
                self.size,
                self.base,
                Event(),
                lambda _: None,
                budget=0.25,
            )
        self.assertLess(time.monotonic() - start, 4)

    async def test_cancellation_reaps_child_before_return(self) -> None:
        self.stub(
            f"open('{self.base}/pid-'+str(os.getpid()),'wb').close();time.sleep(15)"
        )
        task = asyncio.create_task(
            decode_async(
                self.tools,
                self.input,
                "audio/wav",
                self.size,
                self.base,
                lambda _: None,
                (timedelta(seconds=1), timedelta(0)),
            )
        )
        try:
            async with asyncio.timeout(4):
                while not (markers := list(self.base.glob("pid-*"))):
                    await asyncio.sleep(0.02)
            pid = markers[0].name.removeprefix("pid-")
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse((Path("/proc") / pid).exists())

    def test_binary_pin_and_protocols_checked(self) -> None:
        self.stub('print("Supported file protocols: Input: fd pipe Output: fd pipe")')
        self.tools.ffprobe.write_bytes(self.tools.ffmpeg.read_bytes())
        self.tools.ffprobe.chmod(0o700)
        pins = self.tools.pin()
        self.tools.verify(pins)
        self.stub('print("file")')
        with self.assertRaises(ValueError):
            self.tools.verify(pins)
        with self.assertRaises(ValueError):
            self.tools.verify(self.tools.pin())
