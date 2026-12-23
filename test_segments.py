"""G2 离线边界。真实受限 FFmpeg 的完整验证另见 segments_integration.py。"""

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
from unittest.mock import MagicMock, patch

from app_deploy import register_audio, register_segments
from audio_container import aac_track, mp4_boxes, wav_track
from audio_decoder import InvalidAudio, Tools, decode, decode_async
from audio_layout import (
    FORMAT,
    MAX_INPUT,
    MAX_SECONDS,
    RATE,
    STEP,
    TEMPLATE,
    duration,
    instant,
    layout,
    ranges,
    schema,
)
from database import Database
from processing import AUDIO, SEGMENTS, Access, access
from processing_stream import Attempt
from processing_worker import Claim
from raw_models import RawData
from record_format import render_content
from record_storage import register_format
from segments_integration import ORIGIN, tone
from tenon_packages import build_audio, build_segments
from tenon_rpc import Frame, Link, Rejected
from test_raw_api import UploadCase
from test_streams import metadata, synthetic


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

    def test_one_absolute_clock_across_day_boundary(self) -> None:
        self.assertEqual(duration(1), timedelta(microseconds=62))
        self.assertEqual(duration(3), timedelta(microseconds=188))
        data = layout(ORIGIN, STEP * 2 + 4000)
        windows = data["segments"]
        self.assertEqual(windows[0]["ended_at"], "2026-12-24T00:00:15.123456Z")
        self.assertEqual(windows[-1]["ended_at"], "2026-12-24T00:00:45.373456Z")
        self.assertEqual(windows[1]["ended_at"], windows[2]["started_at"])
        self.assertIn("3 段", render_content(schema(), TEMPLATE, data))
        data["pcm"] = "not allowed"
        with self.assertRaises(ValueError):
            render_content(schema(), TEMPLATE, data)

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


class ReceiptTests(IsolatedAsyncioTestCase):
    def attempt(self, raw: RawData) -> Attempt:
        link = Link(asyncio.StreamReader(), "demo.processor", "demo.conversation.main")
        link.refresh(
            {
                "service": SEGMENTS.service,
                "revision": 1,
                "bindings": [{"provider": SEGMENTS.id, "id": "ok", "version": "1.0"}],
            }
        )
        job = Attempt(
            MagicMock(spec=Database), link, MagicMock(spec=Claim), "ok", raw, SEGMENTS
        )
        job.position = raw.file_size_bytes
        job.instance = "worker"
        job.started.set()
        return job

    def test_layout_recomputed_and_identity_rejected(self) -> None:
        raw = synthetic(b"x")
        job = self.attempt(raw)
        job.decoding = True
        row: Frame = {
            "type": "audio_layout",
            "format": FORMAT,
            "evidence": "computed",
            "started_at": instant(raw.started_at),
            "ended_at": instant(raw.started_at + duration(RATE)),
            "data": layout(raw.started_at, RATE),
        }
        args: Frame = {
            "handle": job.handle,
            "size": 1,
            "sha256": raw.sha256,
            "records": [row],
        }
        self.assertEqual(job.validate(args), [row])
        for altered in (
            {"evidence": "user_stated"},
            {"producer": "other"},
            {"type": "audio_integrity"},
            {"ended_at": None},
            {"data": row["data"] | {"segment_count": True}},
            {"data": row["data"] | {"segments": []}},
        ):
            with self.assertRaises(ValueError):
                job.validate(args | {"records": [row | altered]})
        job.decoding = False
        with self.assertRaises(ValueError):
            job.validate(args)

    async def test_authorize_decode_once_on_correct_route_after_digest(self) -> None:
        raw = synthetic(b"x")
        job = self.attempt(raw)
        args: Frame = {"handle": job.handle, "size": 1, "sha256": raw.sha256}
        request: Frame = {
            "service": "ear.decode_input",
            "version": "1.0",
            "method": "decode",
            "caller": {"module": SEGMENTS.id, "instance": "worker"},
            "arguments": args,
        }
        with patch("processing_stream.stream_authorized", return_value=True):
            for wrong in (
                {"service": "ear.streams"},
                {"caller": {"module": AUDIO.id, "instance": "worker"}},
            ):
                with self.assertRaises(Rejected):
                    await job.invoke(request | wrong)
            self.assertEqual(await job.invoke(request), {"admitted": True})
            with self.assertRaises(Rejected):
                await job.invoke(request)
            other = self.attempt(raw)
            with self.assertRaises(Rejected):
                await other.invoke(
                    request
                    | {"arguments": args | {"handle": other.handle, "sha256": "0" * 64}}
                )
            self.assertTrue(other.closed)


class RegistrationTests(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.bundle = self.base / "segments"
        for name in ("ffmpeg", "ffprobe"):
            p = self.base / name
            p.write_text(
                '#!/bin/sh\necho "Supported file protocols: Input: fd pipe Output: fd pipe"\n'
            )
            p.chmod(0o700)
        build_segments(self.bundle, self.base)

    def test_format_conflict_rolls_back_installation(self) -> None:
        with self.db.connect() as conn:
            register_format(conn, FORMAT, schema(), "other")
        with self.assertRaises(ValueError):
            register_segments(self.db, self.bundle)
        with self.db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT id FROM module_installations WHERE id=%s", (SEGMENTS.id,)
                ).fetchone()
            )

    def test_integrity_grant_does_not_enable_decoder(self) -> None:
        probe = self.base / "probe"
        build_audio(probe)
        register_audio(self.db, probe)
        access(self.db, 1, AUDIO, Access(enabled=True, policy_revision=None))
        register_segments(self.db, self.bundle)
        self.assertFalse(access(self.db, 1, SEGMENTS).enabled)
        self.put(metadata(b"fixture"), b"fixture").raise_for_status()
        with self.db.connect() as conn:
            self.assertEqual(
                [
                    row["processor"]
                    for row in conn.execute("SELECT processor FROM processing_tasks")
                ],
                [AUDIO.id],
            )
        with self.assertRaises(ValueError):
            register_audio(self.db, self.bundle)

    def test_binary_pin_and_protocols_checked(self) -> None:
        tools = Tools(self.base / "ffmpeg", self.base / "ffprobe")
        pins = tools.pin()
        tools.ffmpeg.write_text("#!/bin/sh\necho file\n")
        with self.assertRaises(ValueError):
            tools.verify(pins)
        with self.assertRaises(ValueError):
            tools.verify(tools.pin())
