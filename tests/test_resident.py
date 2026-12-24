"""Resident ASR protocol tests; no NPU, model assets or external calls."""

import asyncio
import io
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid7

from modules.speech import moss_worker
from modules.speech.audio_decoder import Segment
from modules.speech.audio_layout import RATE
from modules.speech.speech_contract import (
    FIXTURE,
    RESIDENT,
    execution_proof,
    proof_suffix,
)
from modules.speech.speech_peer import SpeechSlot, pin
from src.ear_core.modules.installation import STAMP, register_speech
from src.ear_core.processing.context import reuse_scope
from src.ear_core.processing.tasks import SPEECH, Access, Task, access
from src.ear_core.processing.worker import Claim, claim_next, task_authorized
from tests.integration.speech import boots
from tests.integration.speech import test_peer as fixture_peer
from tests.test_raw_api import UploadCase
from tests.test_streams import metadata, speech_package

START = datetime(2026, 12, 24, tzinfo=UTC)
WINDOW = Segment(0, RATE, b"\x10\x00" * RATE)
SCOPE = "1" * 64


async def allow(index: int, active: bool) -> None:
    assert index == 0 and active


class PartitionTests(TestCase):
    def test_proof_suffix_binds_mode_model_and_resident_digest(self) -> None:
        digest = "f" * 64
        self.assertEqual(proof_suffix(FIXTURE, None, None), ":" + FIXTURE)
        self.assertEqual(
            proof_suffix(FIXTURE, RESIDENT, digest), f":{FIXTURE}:{RESIDENT}:{digest}"
        )
        for model, mode, sha in (
            (FIXTURE, None, digest),
            (FIXTURE, RESIDENT, None),
            (FIXTURE, RESIDENT, "F" * 64),
            (FIXTURE, "unknown", digest),
            ("other", None, None),
        ):
            with self.assertRaises(ValueError):
                proof_suffix(model, mode, sha)

    def test_scope_is_an_ephemeral_comparison_key_not_the_claim(self) -> None:
        claim = Claim(1, MagicMock(spec=Task), uuid7(), uuid7(), (uuid7(), uuid7()))
        scope = reuse_scope(claim, "a", "i")
        self.assertEqual(scope, reuse_scope(replace(claim, claim_id=uuid7()), "a", "i"))
        for changed in [
            replace(claim, user_id=2),
            replace(claim, policy_revision=uuid7()),
            replace(claim, delivery=(uuid7(), claim.delivery[1])),
            replace(claim, delivery=(claim.delivery[0], uuid7())),
        ]:
            self.assertNotEqual(scope, reuse_scope(changed, "a", "i"))
        self.assertNotEqual(scope, reuse_scope(claim, "b", "i"))
        self.assertNotEqual(scope, reuse_scope(claim, "a", "j"))

    def test_moss_adapter_serializes_each_batch_without_user_context(self) -> None:
        # Run the real framing loop, replacing only the model and device methods.
        src = io.BytesIO()
        out = io.BytesIO()
        engine = MagicMock()
        rr = MagicMock()
        rr._generation.return_value.tokens = 3
        rr._speech.return_value = [
            MagicMock(start=0, end=1, speaker="S01", text="测试")
        ]
        for token in ["a" * 32, "b" * 32]:
            src.write(
                json.dumps({"batch": token, "index": 0, "frames": RATE}).encode()
                + b"\n"
                + WINDOW.pcm_s16le
            )
            src.write(
                json.dumps({"finish": token, "count": 1, "seal": "e" * 32}).encode()
                + b"\n"
            )
        src.seek(0)
        moss_worker.handle(src, out, engine, rr)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(rows), 4)
        for i, token in enumerate(["a" * 32, "b" * 32]):
            self.assertEqual(rows[i * 2]["batch"], token)
            self.assertEqual(rows[i * 2]["index"], 0)
            self.assertEqual(rows[i * 2 + 1], {"released": token, "seal": "e" * 32})
        self.assertEqual(rr._speech.call_count, 2)
        original = (
            json.dumps({"index": 0, "frames": RATE}).encode() + b"\n" + WINDOW.pcm_s16le
        )
        single = io.BytesIO()
        moss_worker.handle(io.BytesIO(original), single, engine, rr)
        self.assertNotIn("batch", json.loads(single.getvalue()))

    def test_moss_refuses_missing_or_mismatched_boundaries(self) -> None:
        for msg in [
            {"finish": "a" * 32, "count": True, "seal": "b" * 32},
            {"finish": "a" * 32, "count": 1, "seal": "b" * 32},
            {"batch": "a" * 32, "index": 1, "frames": RATE},
            {"batch": "a" * 32, "index": 0, "frames": RATE, "account": 1},
        ]:
            with self.assertRaises(ValueError):
                moss_worker.handle(
                    io.BytesIO(json.dumps(msg).encode() + b"\n"),
                    io.BytesIO(),
                    None,
                    None,
                )

    def test_moss_rejects_duplicate_header_and_abandoned_batch(self) -> None:
        with self.assertRaisesRegex(ValueError, "duplicate header"):
            moss_worker.handle(
                io.BytesIO(b'{"frames":16000,"index":0,"index":1}\n'),
                io.BytesIO(),
                None,
                None,
            )
        request = (
            json.dumps({"batch": "0" * 32, "frames": RATE, "index": 0}).encode()
            + b"\n"
            + WINDOW.pcm_s16le
        )

        def consume(source: io.BytesIO, *_: object) -> dict[str, object]:
            self.assertEqual(source.read(2 * RATE), WINDOW.pcm_s16le)
            return {"index": 0, "status": "complete"}

        with patch.object(moss_worker, "infer", side_effect=consume):
            with self.assertRaises(EOFError):
                moss_worker.handle(io.BytesIO(request), io.BytesIO(), None, None)
            forged = (
                json.dumps({"finish": "1" * 32, "count": 1, "seal": "2" * 32}).encode()
                + b"\n"
            )
            with self.assertRaises(ValueError):
                moss_worker.handle(
                    io.BytesIO(request + forged), io.BytesIO(), None, None
                )


class SlotTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory(dir="/var/tmp")))
        self.executable = fixture_peer(self.root, resident=True)
        self.slot = SpeechSlot(pin(self.executable, FIXTURE, resident=True), self.root)
        self.addAsyncCleanup(self.slot.close)

    async def run_batch(self) -> str:
        result = await self.slot.run([WINDOW], START, allow, SCOPE)
        self.assertEqual(len(result), 1)
        return boots(self.root)[-1]

    async def test_late_or_unacknowledged_reply_destroys_session(self) -> None:
        for problem in ["stale", "bad-ack"]:
            pid = await self.run_batch()
            n = len(boots(self.root))
            flag = self.root / problem
            flag.touch()
            with self.assertRaises(ValueError):
                await self.run_batch()
            self.assertFalse((Path("/proc") / pid).exists())
            self.assertEqual(len(boots(self.root)), n)
            self.assertEqual(flag.resolve(), self.root / problem)
            flag.unlink()
            self.assertNotEqual(await self.run_batch(), pid)

    async def test_startup_failure_and_rebuild_only_on_next_batch(self) -> None:
        marker = self.root / "bad-start"
        marker.touch()
        with self.assertRaises(ValueError):
            await self.run_batch()
        (failed,) = boots(self.root)
        self.assertFalse((Path("/proc") / failed).exists())
        self.assertEqual(marker.resolve(), self.root / "bad-start")
        marker.unlink()
        self.assertNotEqual(await self.run_batch(), failed)

    async def test_timeout_terminates_warm_child_no_implicit_replay(self) -> None:
        pid = await self.run_batch()
        (self.root / "pause").touch()
        with (
            patch("modules.speech.speech_peer.WINDOW_TIMEOUT", 0.3),
            self.assertRaises(TimeoutError),
        ):
            await self.run_batch()
        self.assertFalse((Path("/proc") / pid).exists())
        self.assertEqual(boots(self.root), [pid])
        self.assertEqual((self.root / "events").read_text().count("window "), 2)

    async def test_no_reuse_on_expiry_or_session_limit(self) -> None:
        with patch("modules.speech.speech_peer.IDLE_SECONDS", 0.15):
            pid = await self.run_batch()
        async with asyncio.timeout(4):
            while (Path("/proc") / pid).exists():
                await asyncio.sleep(0.02)
        with patch("modules.speech.speech_peer.MAX_BATCHES", 2):
            second = await self.run_batch()
            self.assertNotEqual(second, pid)
            self.assertEqual(await self.run_batch(), second)
            self.assertFalse((Path("/proc") / second).exists())
            self.assertNotEqual(await self.run_batch(), second)

    async def test_protocol_mismatch_refuses_pcm(self) -> None:
        other = self.root / "single"
        other.mkdir()
        old = fixture_peer(other)
        session = SpeechSlot(pin(old, FIXTURE, resident=True), other)
        with self.assertRaisesRegex(ValueError, "incompatible"):
            await session.run([WINDOW], START, allow, SCOPE)
        self.assertNotIn("window", (other / "events").read_text())

    async def test_missing_scope_or_changed_executable_fails_closed(self) -> None:
        with self.assertRaises(ValueError):
            await self.slot.run([WINDOW], START, allow)
        self.assertFalse((self.root / "events").exists())
        pid = await self.run_batch()
        self.executable.write_text(f"#!{sys.executable} -IS\nraise RuntimeError\n")
        with self.assertRaisesRegex(ValueError, "identity changed"):
            await self.run_batch()
        self.assertFalse((Path("/proc") / pid).exists())


class ResidentRegistration(UploadCase):
    def test_resident_identity_not_interchangeable_with_one_shot(self) -> None:
        pkg = speech_package(self.base, resident=True)
        register_speech(self.db, pkg)
        access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))
        self.put(metadata(b"q"), b"q").raise_for_status()
        claim = claim_next(self.db, SPEECH.id)
        assert claim
        proof = json.loads((pkg / STAMP).read_bytes())["proof"]
        peer = json.loads((pkg / "peer.json").read_bytes())
        self.assertTrue(task_authorized(self.db, claim, execution_proof(proof, peer)))
        cold = {k: v for k, v in peer.items() if k != "mode"}
        for other in (cold, peer | {"sha256": "0" * 64}):
            self.assertFalse(
                task_authorized(self.db, claim, execution_proof(proof, other))
            )
        self.assertFalse(task_authorized(self.db, claim, proof))
