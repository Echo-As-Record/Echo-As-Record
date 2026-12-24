"""G3 socket-independent protocol fences and isolated database registration."""

import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock, patch

from modules.speech.audio_decoder import Segment
from modules.speech.audio_layout import RATE, STEP, duration, ranges
from modules.speech.speech_contract import (
    FIXTURE,
    FORMAT,
    MAX_FRAMES,
    MODEL,
    candidate,
    schema,
    validate,
)
from modules.speech.speech_peer import pin, receive, transcribe
from src.ear_core.database import Database
from src.ear_core.modules.installation import STAMP, register_speech
from src.ear_core.processing.stream import Attempt
from src.ear_core.processing.tasks import CONVERSATION, SPEECH, Access, access
from src.ear_core.processing.worker import Claim, claim_next, stream_authorized
from src.ear_core.records.formats import render_content
from src.ear_core.records.storage import register_format
from src.tenon_rpc import Frame, Link, Rejected
from tests.integration.speech import test_peer as fixture_peer
from tests.test_raw_api import UploadCase
from tests.test_streams import metadata, speech_package, synthetic

START = datetime(2026, 12, 23, 23, 59, 45, 123456, tzinfo=UTC)
TURN: Frame = {
    "first_frame": 0,
    "after_frame": RATE,
    "speaker": "S01",
    "text": "synthetic",
}
SIZE = 38 * RATE


def row(index: int = 0) -> Frame:
    return candidate(START, MODEL, index, ranges(SIZE)[index], TURN)


class ContractTests(TestCase):
    def test_window_local_speaker_and_absolute_clock(self) -> None:
        first, second = row(), row(1)
        validate([first, second], START, MODEL, SIZE, [True, True])
        self.assertEqual(second["started_at"], "2026-12-24T00:00:15.123456Z")
        self.assertEqual(second["ended_at"], "2026-12-24T00:00:16.123456Z")
        self.assertEqual(second["data"]["first_frame"], STEP)
        self.assertEqual(second["data"]["speaker"], "S01")
        self.assertEqual(second["data"]["window"], 1)
        self.assertEqual(render_content(schema(), "{text}", first["data"]), "synthetic")
        self.assertEqual(first["evidence"], "inferred")

    def test_invalid_times_identity_format_and_untrusted_fields(self) -> None:
        for extra in (
            {"first_frame": -1},
            {"after_frame": RATE + 1},
            {"after_frame": 0},
            {"speaker": "real person"},
            {"text": " "},
            {"text": "abc\0def"},
            {"text": "x" * 16385},
            {"first_frame": False},
            {"user_id": 1},
        ):
            with self.assertRaises(ValueError):
                candidate(START, MODEL, 0, (0, RATE), TURN | extra)
        for error in (
            {"evidence": "observed"},
            {"producer": SPEECH.id},
            {"type": "base"},
            {"ended_at": None},
            {"user_id": 2},
            {"data": row()["data"] | {"window": False}},
        ):
            with self.assertRaises(ValueError):
                validate([row() | error, row(1)], START, MODEL, SIZE, [True, True])

    def test_reject_missing_duplicate_reordered_cross_model_and_large_batch(
        self,
    ) -> None:
        for rows in (
            [row()],
            [row(), row(), row(1)],
            [row(1), row()],
            [],
            [row()] * 101,
        ):
            with self.assertRaises(ValueError):
                validate(rows, START, MODEL, SIZE, [True, True])
        with self.assertRaises(ValueError):
            validate([row(), row(1)], START, FIXTURE, SIZE, [True, True])
        with self.assertRaises(ValueError):
            validate([], START, MODEL, MAX_FRAMES + 1, [False, False])
        large = [
            candidate(
                START,
                MODEL,
                0,
                (0, STEP),
                TURN | {"first_frame": n, "text": "z" * 16384},
            )
            for n in range(17)
        ]
        with self.assertRaises(ValueError):
            validate(large, START, MODEL, STEP, [True])
        validate([], START, MODEL, SIZE, [False, False])
        validate([row(1)], START, MODEL, SIZE, [False, True])


class PermissionTests(IsolatedAsyncioTestCase):
    async def test_recognition_and_each_window_need_current_grant(self) -> None:
        link = Link(asyncio.StreamReader(), "demo.processor", "demo.conversation.main")
        snapshot = {
            "service": SPEECH.service,
            "revision": 1,
            "bindings": [{"id": "b", "provider": SPEECH.id, "version": "1.0"}],
        }
        link.refresh(snapshot)
        raw = synthetic(b"x").model_copy(
            update={"started_at": START, "ended_at": START + duration(SIZE)}
        )
        attempt = Attempt(
            MagicMock(spec=Database), link, MagicMock(spec=Claim), "b", raw
        )
        attempt.position = 1
        attempt.instance = "i"
        attempt.started.set()
        attempt.model = MODEL

        async def invoke(name: str, **extra: object) -> Frame:
            return await attempt.invoke(
                {
                    "service": SPEECH.stream_service,
                    "version": "1.0",
                    "method": name,
                    "caller": {"module": SPEECH.id, "instance": "i"},
                    "arguments": {"handle": attempt.handle, **extra},
                }
            )

        with patch(
            "src.ear_core.processing.stream.stream_authorized", return_value=True
        ):
            with self.assertRaises(Rejected):
                await invoke("recognize", frames=SIZE)
            await invoke("decode", size=1, sha256=raw.sha256)
            for n in (True, 0, SIZE - RATE, MAX_FRAMES + 1):
                with self.assertRaises(Rejected):
                    await invoke("recognize", frames=n)
            await invoke("recognize", frames=SIZE)
            with self.assertRaises(Rejected):
                await invoke("recognize", frames=SIZE)
            with self.assertRaises(Rejected):
                await invoke("window", index=1, voiced=True)
            await invoke("window", index=0, voiced=True)
            with self.assertRaises(Rejected):
                await invoke("window", index=0, voiced=True)
            link.refresh(snapshot | {"revision": 2, "bindings": []})
            with self.assertRaises(Rejected):
                await invoke("window", index=1, voiced=True)
            self.assertEqual(attempt.voiced, [True])

    async def test_duplicate_keys_and_extra_output_denied(self) -> None:
        for line in (b'{"index":1,"index":2}\n', b"{}", b"{}\r\n", b'"text"\n'):
            reader = asyncio.StreamReader()
            reader.feed_data(line)
            reader.feed_eof()
            with self.assertRaises((TypeError, ValueError)):
                await receive(reader)

    async def test_child_exit_and_shape_checked_even_after_response(self) -> None:
        with TemporaryDirectory(dir="/var/tmp") as tmp:
            root = Path(tmp)
            peer = root / "worker"
            chunk = Segment(0, RATE, b"xx" * RATE)

            async def admit(index: int, active: bool) -> None:
                self.assertTrue(active)

            for status, exit_code, extra in [
                ("partial", 0, ""),
                ("complete", 3, ""),
                ("complete", 0, "print(42)"),
            ]:
                peer.write_text(f"""#!{sys.executable} -IS
import sys,json
print(json.dumps(dict(ready=True,model={FIXTURE!r})),flush=True)
sys.stdin.buffer.readline();sys.stdin.buffer.read(32000)
print(json.dumps(dict(index=0,status={status!r},segments=[{TURN!r}])),flush=True)
{extra}
sys.exit({exit_code})
""")
                peer.chmod(0o700)
                with self.assertRaises(ValueError):
                    await transcribe(pin(peer, FIXTURE), root, [chunk], START, admit)

    async def test_changed_worker_is_not_launched(self) -> None:
        with TemporaryDirectory(dir="/var/tmp") as tmp:
            root = Path(tmp)
            peer = fixture_peer(root)
            stamp = pin(peer, FIXTURE)
            peer.write_text("#!/bin/sh\nexit 1\n")

            async def deny(index: int, active: bool) -> None:
                self.fail("must not issue")

            with self.assertRaisesRegex(ValueError, "identity changed"):
                await transcribe(
                    stamp, root, [Segment(0, RATE, bytes(RATE * 2))], START, deny
                )


class SpeechRegistrationTests(UploadCase):
    def test_sdk_files_are_paired_and_covered_by_delivery(self) -> None:
        pkg = speech_package(self.base)
        sdk = pkg / "tenon_sdk.py"
        sdk.write_bytes(sdk.read_bytes() + b"\n# modified after assembly\n")
        with self.assertRaisesRegex(ValueError, "invalid audio delivery"):
            register_speech(self.db, pkg)
        # 只拷贝正常交付的一部分；不能把缺许可证的新包当成旧包登记。
        partial = self.base / "partial"
        partial.mkdir()
        for file in pkg.iterdir():
            if file.name != "TENON-LICENSE":
                (partial / file.name).write_bytes(file.read_bytes())
        with self.assertRaisesRegex(ValueError, "unexpected audio package layout"):
            register_speech(self.db, partial)

    def test_format_conflict_rolls_back_installation(self) -> None:
        pkg = speech_package(self.base)
        with self.db.connect() as conn:
            register_format(conn, FORMAT, schema(), "other")
        with self.assertRaises(ValueError):
            register_speech(self.db, pkg)
        with self.db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT id FROM module_installations WHERE id=%s", (SPEECH.id,)
                ).fetchone()
            )

    def test_distinct_processor_access_and_model_proof(self) -> None:
        access(self.db, 1, CONVERSATION, Access(enabled=True, policy_revision=None))
        pkg = speech_package(self.base)
        self.assertEqual(register_speech(self.db, pkg), register_speech(self.db, pkg))
        self.assertFalse(access(self.db, 1, SPEECH).enabled)
        self.put(metadata(b"a"), b"a").raise_for_status()
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        self.put(metadata(b"b"), b"b").raise_for_status()
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        proof = json.loads((pkg / STAMP).read_bytes())["proof"]
        self.assertTrue(stream_authorized(self.db, claim, proof + ":" + FIXTURE))
        self.assertFalse(stream_authorized(self.db, claim, proof + ":" + MODEL))
        self.assertFalse(stream_authorized(self.db, claim, proof))
        self.assertTrue(access(self.db, 1, CONVERSATION).enabled)
