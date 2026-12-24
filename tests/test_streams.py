"""转写受控原件流回归。套接字测试不依赖 Docker，数据库用例复用隔离上传夹具。"""

import asyncio
import io
import socket
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid7

from modules.speech.audio_layout import RATE
from modules.speech.build_package import build as assemble
from modules.speech.delivery import inspect_speech
from modules.speech.speech_contract import FIXTURE, candidate
from src.ear_core.database import Database
from src.ear_core.modules.installation import STAMP, register_speech, stage_processor
from src.ear_core.processing.context import WINDOW, TaskContext
from src.ear_core.processing.registry import TASK_SERVICE
from src.ear_core.processing.tasks import (
    SPEECH,
    Access,
    RunRequest,
    access,
    request_run,
    task_by_id,
)
from src.ear_core.processing.worker import (
    Claim,
    claim_next,
    finish,
    recover_expired,
    renew,
    task_authorized,
)
from src.ear_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Link, Rejected
from tests.integration.speech import test_peer as fixture_peer
from tests.test_raw_api import ROOT, UploadCase, capture

PROOF = "f" * 64


def metadata(data: bytes) -> Frame:
    return capture(data) | {
        "type": "audio",
        "media_type": "audio/mp4",
        "file_name": "sample.m4a",
        "format": None,
        "timezone": None,
    }


def synthetic(data: bytes) -> RawData:
    return RawData.model_validate(
        metadata(data) | {"user_id": 1, "uploaded_at": "2026-12-24T02:00:00Z"}
    )


def speech_package(base: Path, name: str = "speech", *, resident: bool = False) -> Path:
    for filename in ("ffmpeg", "ffprobe"):
        tool = base / filename
        tool.write_text(
            '#!/bin/sh\necho "Supported file protocols: Input: fd pipe Output: fd pipe"\n'
        )
        tool.chmod(0o700)
    package = base / name
    source = base / (name + "-source")
    digest = assemble(
        source,
        base,
        fixture_peer(base, resident=resident),
        fixture=True,
        resident=resident,
    )
    stage_processor(source, package)
    assert inspect_speech(package).fingerprint == digest
    return package


class AudioTypeTest(TestCase):
    def test_exact_format_and_media_instead_of_extension(self) -> None:
        raw = synthetic(b"fixture")
        assert SPEECH.matches(raw)
        assert SPEECH.matches(
            raw.model_copy(update={"media_type": "audio/wav", "file_name": None})
        )
        for fields in (
            {"format": "other.audio.v1"},
            {"media_type": "audio/ogg"},
            {"media_type": None},
            {"type": "imu"},
        ):
            self.assertFalse(SPEECH.matches(raw.model_copy(update=fields)))

    def test_distinct_private_delivery_per_assembly(self) -> None:
        with TemporaryDirectory() as tmp:
            a = speech_package(Path(tmp), "a")
            b = speech_package(Path(tmp), "b")
            self.assertNotEqual((a / STAMP).read_bytes(), (b / STAMP).read_bytes())
            self.assertEqual(
                {p.name for p in a.iterdir()},
                {
                    "run",
                    "delivery.py",
                    "tenon_sdk.py",
                    "TENON-LICENSE",
                    "tenon_speech.py",
                    STAMP,
                    "package.toml",
                    "audio_container.py",
                    "audio_decoder.py",
                    "audio_child.py",
                    "audio_layout.py",
                    "speech_contract.py",
                    "speech_peer.py",
                    "decoder.json",
                    "peer.json",
                },
            )
            self.assertEqual((a / STAMP).stat().st_mode & 0o077, 0)


class StreamTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.link = Link(asyncio.StreamReader())
        self.snapshot = {
            "service": SPEECH.service,
            "revision": 1,
            "bindings": [{"id": "binding", "provider": SPEECH.id, "version": "1.0"}],
        }
        self.link.refresh(self.snapshot)
        self.data = b"x" * WINDOW + b"!!!"
        self.stream = io.BytesIO(self.data)
        self.attempt = TaskContext(
            MagicMock(spec=Database),
            self.link,
            MagicMock(spec=Claim),
            "binding",
            synthetic(self.data),
            SPEECH,
        )
        self.allowed = True

        def authorize(_d: Database, _c: Claim, p: str | None) -> bool:
            return self.allowed and p in (None, PROOF)

        self.enterContext(
            patch(
                "src.ear_core.processing.context.task_authorized",
                side_effect=authorize,
            )
        )
        self.handshake = {
            "ticket": self.attempt.ticket,
            "proof": PROOF,
        }
        self.auth = {"handle": self.attempt.handle}

    async def invoke(
        self, method: str, args: Frame, instance: str = "current"
    ) -> Frame:
        return await self.attempt.invoke(
            {
                "service": TASK_SERVICE,
                "version": "1.0",
                "caller": {"module": SPEECH.id, "instance": instance},
                "method": method,
                "arguments": args,
            }
        )

    async def open(self) -> None:
        reply = await self.invoke("accept", self.handshake)
        self.assertEqual(
            set(reply),
            {
                "handle",
                "file_size_bytes",
                "started_at",
                "ended_at",
                "media_type",
                "type",
                "format",
                "timezone",
            },
        )
        self.attempt.started.set()

    async def issue(self) -> Frame:
        return await self.invoke("next", self.auth | {"offset": self.attempt.position})

    async def redeem(self, window: Frame) -> bytes:
        peer, other = socket.socketpair()
        loop = asyncio.get_running_loop()
        with peer, other:
            peer.setblocking(False)
            other.setblocking(False)

            async def server():
                try:
                    await self.attempt.deliver(peer, self.stream)
                finally:
                    peer.shutdown(socket.SHUT_WR)

            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(server())
                await loop.sock_sendall(other, bytes.fromhex(window["key"]))
                chunks: list[bytes] = []
                while data := await loop.sock_recv(other, 65536):
                    chunks.append(data)
            return b"".join(chunks)

    def receipt(self) -> Frame:
        return self.auth | {
            "size": len(self.data),
            "sha256": self.attempt.raw.sha256,
        }

    def result(self) -> Frame:
        return self.receipt() | {"records": []}

    async def test_reject_foreign_ticket_proof_instance_binding_and_selector(
        self,
    ) -> None:
        for extra in (
            {"ticket": "fake"},
            {"model": "other"},
            {"mode": "invalid"},
            {"proof": "0" * 64},
            {"user_id": 1},
            {"raw_data_id": str(uuid7())},
        ):
            with self.assertRaises(Rejected):
                await self.invoke("accept", self.handshake | extra)
        await self.open()
        with self.assertRaises(Rejected):
            await self.invoke("accept", self.handshake)
        with self.assertRaises(Rejected):
            await self.invoke("next", self.auth | {"offset": 0}, "other")
        for extra in (
            {"offset": True},
            {"offset": -1},
            {"offset": 1},
            {"offset": 0, "path": "test"},
            {"offset": 0, "handle": "fake"},
        ):
            with self.assertRaises(Rejected):
                await self.invoke("next", self.auth | extra)
        self.link.refresh(self.snapshot | {"revision": 2, "bindings": []})
        with self.assertRaises(Rejected):
            await self.issue()

    async def test_redeem_only_once_in_order_and_empty_candidate(self) -> None:
        await self.open()
        window = await self.issue()
        with self.assertRaises(Rejected):
            await self.issue()
        self.assertEqual(await self.redeem(window | {"key": "00" * 32}), b"")
        self.assertEqual(await self.redeem(window), self.data[:WINDOW])
        last = await self.issue()
        self.assertEqual(last["size"], 3)
        self.assertEqual(await self.redeem(window), b"")
        self.assertEqual(await self.redeem(last), b"!!!")
        with self.assertRaises(Rejected):
            await self.issue()
        self.assertEqual(
            await self.invoke("verify", self.receipt()), {"verified": True}
        )
        with self.assertRaises(Rejected):
            await self.invoke("verify", self.receipt())
        for obsolete in ("decode", "recognize", "window"):
            with self.assertRaises(Rejected):
                await self.invoke(obsolete, self.auth)
        self.assertEqual(
            await self.invoke("complete", self.result()), {"received": True}
        )
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.result())
        self.assertEqual(self.attempt.rows, [])

    async def test_decode_needs_correct_route_and_matching_digest(self) -> None:
        await self.open()
        self.attempt.position = len(self.data)
        request: Frame = {
            "service": TASK_SERVICE,
            "version": "1.0",
            "method": "verify",
            "caller": {"module": SPEECH.id, "instance": "current"},
            "arguments": self.receipt(),
        }
        for wrong in (
            {"service": "ear.processing"},
            {"caller": {"module": "lab.other.main", "instance": "current"}},
        ):
            with self.assertRaises(Rejected):
                await self.attempt.invoke(request | wrong)
        with self.assertRaises(Rejected):
            await self.invoke("verify", self.receipt() | {"sha256": "0" * 64})
        self.assertTrue(self.attempt.closed)
        self.assertFalse(self.attempt.verified)

    async def test_heartbeat_does_not_fake_progress(self) -> None:
        await self.open()
        progress = self.attempt.last_progress
        with patch(
            "src.ear_core.processing.context.renew", return_value=True
        ) as renew_lease:
            self.assertEqual(await self.invoke("heartbeat", self.auth), {})
            renew_lease.assert_called_once_with(
                self.attempt.db,
                self.attempt.claim,
                self.attempt.current,
                self.attempt.deadline,
            )
        self.assertEqual(self.attempt.last_progress, progress)
        with (
            patch("src.ear_core.processing.context.renew", return_value=False),
            self.assertRaises(Rejected),
        ):
            await self.invoke("heartbeat", self.auth)

    async def test_revoke_between_issue_and_redemption(self) -> None:
        await self.open()
        window = await self.issue()
        self.allowed = False
        self.assertEqual(await self.redeem(window), b"")
        self.assertEqual(self.stream.tell(), 0)
        self.assertTrue(self.attempt.closed)

    async def test_revoke_while_reading_rechecks_before_write(self) -> None:
        await self.open()
        window = await self.issue()
        read = self.stream.read

        def revoke(n: int) -> bytes:
            self.allowed = False
            return read(n)

        with patch.object(self.stream, "read", side_effect=revoke):
            self.assertEqual(await self.redeem(window), b"")
        self.assertEqual(self.attempt.position, 0)

    async def test_invalid_receipt_and_premature_completion(self) -> None:
        await self.open()
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.result())
        self.assertEqual(self.attempt.failure, "invalid-result")
        self.attempt.position = len(self.data)
        self.assertEqual(self.attempt.validate(self.result()), [])
        for extra in (
            {"size": 1},
            {"sha256": "0" * 64},
            {"records": "invalid"},
            {"user_id": 1},
        ):
            with self.assertRaises((ValueError, TypeError)):
                self.attempt.validate(self.result() | extra)

    async def test_expired_window_or_deadline_cannot_extend_lease(self) -> None:
        await self.open()
        window = await self.issue()
        assert self.attempt.window is not None
        self.attempt.window = replace(
            self.attempt.window, deadline=time.monotonic() - 1
        )
        self.assertEqual(await self.redeem(window), b"")
        self.assertFalse(self.attempt.current())
        self.attempt.closed = False
        self.attempt.done.clear()
        self.attempt.deadline = time.monotonic() - 1
        self.assertFalse(self.attempt.current())
        with self.assertRaises(Rejected):
            await self.invoke("heartbeat", self.auth)

    async def test_short_source_fails_entire_attempt(self) -> None:
        await self.open()
        window = await self.issue()
        self.stream = io.BytesIO(b"truncated")
        self.assertEqual(await self.redeem(window), b"")
        self.assertTrue(self.attempt.closed)
        self.assertIsNone(self.attempt.rows)

    async def test_closed_peer_cannot_retry_window(self) -> None:
        await self.open()
        window = await self.issue()
        peer, other = socket.socketpair()
        with peer, other:
            peer.setblocking(False)
            other.sendall(bytes.fromhex(window["key"]))
            other.close()
            await self.attempt.deliver(peer, self.stream)
        self.assertEqual(self.attempt.position, 0)
        self.assertEqual(await self.redeem(window), b"")
        self.assertTrue(self.attempt.closed)

    async def test_slow_consumer_cannot_hold_window_forever(self) -> None:
        await self.open()
        window = await self.issue()
        assert self.attempt.window
        self.attempt.window = replace(
            self.attempt.window, deadline=time.monotonic() + 0.25
        )
        peer, other = socket.socketpair()
        with peer, other:
            peer.setblocking(False)
            peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            other.sendall(bytes.fromhex(window["key"]))
            async with asyncio.timeout(3):
                await self.attempt.deliver(peer, self.stream)
        self.assertEqual(self.attempt.position, 0)
        self.assertEqual(self.attempt.failure, "interrupted")
        self.assertIsNone(self.attempt.window)


class AudioDatabaseTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        self.folder = speech_package(self.base)
        self.approved = inspect_speech(self.folder).fingerprint
        self.payload = b"test"
        self.meta = metadata(self.payload)

    def enable(self) -> None:
        register_speech(self.db, self.folder, expected_fingerprint=self.approved)
        access(self.db, 1, SPEECH, Access(enabled=True, policy_revision=None))

    def claim(self) -> Claim:
        self.enable()
        self.put(self.meta, self.payload).raise_for_status()
        claimed = claim_next(self.db, SPEECH.id)
        assert claimed
        return claimed

    def test_no_registration_no_access_and_no_automatic_backfill(self) -> None:
        modules = (
            self.client.get("/api/dev0-1/modules", headers=self.headers)
            .raise_for_status()
            .json()["modules"]
        )
        self.assertEqual(modules, [])
        self.put(self.meta, self.payload).raise_for_status()
        self.enable()
        self.assertEqual(self.put(self.meta, self.payload).status_code, 200)
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        self.assertTrue(access(self.db, 1, SPEECH).enabled)

    def test_registration_idempotent_but_no_replacement_or_tampering(self) -> None:
        self.assertEqual(
            register_speech(self.db, self.folder, expected_fingerprint=self.approved),
            register_speech(self.db, self.folder, expected_fingerprint=self.approved),
        )
        other = speech_package(self.base, "second")
        with self.assertRaises(ValueError):
            register_speech(
                self.db, other, expected_fingerprint=inspect_speech(other).fingerprint
            )
        (self.folder / "run").write_text("changed")
        with self.assertRaises(ValueError):
            register_speech(self.db, self.folder, expected_fingerprint=self.approved)

    def test_wrong_type_format_and_media_are_not_claimed(self) -> None:
        self.enable()
        for extra in (
            {"format": "demo.sound.v1"},
            {"media_type": "audio/ogg"},
            {"type": "imu"},
        ):
            data: dict[str, object] = metadata(self.payload)
            data.update(extra)
            self.put(data, self.payload).raise_for_status()
            path = f"{ROOT}/{data['id']}/processing/{SPEECH.id}"
            self.assertIsNone(
                self.client.get(path, headers=self.headers).json()["latest"]
            )
            self.assertEqual(
                self.client.post(
                    path,
                    headers=self.headers,
                    json={
                        "request_id": str(uuid7()),
                        "policy_revision": str(
                            access(self.db, 1, SPEECH).policy_revision
                        ),
                        "retry_processing_id": None,
                    },
                ).status_code,
                422,
            )
        self.assertIsNone(claim_next(self.db, SPEECH.id))

    def test_expired_attempt_no_replay_and_explicit_retry_fences_old_claim(
        self,
    ) -> None:
        old = self.claim()
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET lease_until=clock_timestamp()-interval '1 second'"
            )
        self.assertFalse(renew(self.db, old, lambda: True))
        self.assertEqual(recover_expired(self.db), 1)
        self.assertEqual(recover_expired(self.db), 0)
        self.assertIsNone(claim_next(self.db, SPEECH.id))
        task = request_run(
            self.db,
            1,
            old.task.raw_data_id,
            SPEECH,
            RunRequest(
                request_id=uuid7(),
                policy_revision=old.policy_revision,
                retry_processing_id=old.task.id,
            ),
        )
        fresh = claim_next(self.db, SPEECH.id)
        assert fresh
        self.assertEqual(fresh.task.id, task.id)
        self.assertNotEqual(fresh.claim_id, old.claim_id)
        self.assertFalse(renew(self.db, old, lambda: True))
        self.assertFalse(finish(self.db, old, []))
        self.assertFalse(renew(self.db, fresh, lambda: False))
        self.assertTrue(renew(self.db, fresh, lambda: True))
        self.assertTrue(finish(self.db, fresh, []))
        self.assertEqual(task_by_id(self.db, 1, task.id).result_count, 0)

    def test_delivery_and_final_fence_rollback(self) -> None:
        claim = self.claim()
        self.assertFalse(task_authorized(self.db, claim, PROOF))
        self.assertTrue(
            task_authorized(
                self.db, claim, inspect_speech(self.folder).execution_proof()
            )
        )
        self.assertFalse(task_authorized(self.db, replace(claim, user_id=2)))
        self.assertFalse(
            task_authorized(self.db, replace(claim, delivery=(uuid7(), uuid7())))
        )
        row = candidate(
            synthetic(self.payload).started_at,
            FIXTURE,
            0,
            (0, RATE),
            {
                "first_frame": 0,
                "after_frame": RATE,
                "speaker": "S01",
                "text": "fixture",
            },
        )
        self.assertFalse(finish(self.db, claim, [row], lambda: False))
        self.assertEqual(task_by_id(self.db, 1, claim.task.id).status, "running")
        with self.db.connect() as conn:
            self.assertFalse(
                conn.execute(
                    "SELECT 1 FROM records WHERE processing_id=%s", (claim.task.id,)
                ).fetchone()
            )
        access(
            self.db,
            1,
            SPEECH,
            Access(enabled=False, policy_revision=claim.policy_revision),
        )
        self.assertFalse(renew(self.db, claim, lambda: True))
        self.assertFalse(finish(self.db, claim, []))
