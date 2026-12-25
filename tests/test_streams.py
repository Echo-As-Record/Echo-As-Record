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

from src.ear_core.common import API_PREFIX
from src.ear_core.database import Database
from src.ear_core.processing.context import WINDOW
from src.ear_core.processing.live_context import LiveContext
from src.ear_core.processing.live_tasks import Attempt, LiveRun
from src.ear_core.processing.outcomes import complete, history
from src.ear_core.processing.registry import TASK_SERVICE
from src.ear_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Rejected
from tests.live_support import (
    NAME,
    PAYLOAD,
    LiveCase,
    candidate,
    make_lane,
    metadata,
    rpc,
)


def synthetic(data: bytes) -> RawData:
    return RawData.model_validate(
        metadata(data) | {"user_id": 1, "uploaded_at": "2026-12-24T02:00:00Z"}
    )


class AudioTypeTest(TestCase):
    def test_exact_format_and_media_instead_of_extension(self) -> None:
        raw = synthetic(b"fixture")
        processor = LiveRun.start(candidate(), lambda: True).processor
        self.assertTrue(processor.matches(raw))
        assert processor.matches(
            raw.model_copy(update={"media_type": "audio/wav", "file_name": None})
        )
        for fields in (
            {"format": "other.audio.v1"},
            {"media_type": "audio/ogg"},
            {"media_type": None},
            {"type": "imu"},
        ):
            self.assertFalse(processor.matches(raw.model_copy(update=fields)))


class StreamTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.data = b"x" * WINDOW + b"!!!"
        self.stream = io.BytesIO(self.data)
        root = Path(self.enterContext(TemporaryDirectory()))
        lane = make_lane(MagicMock(spec=Database), root)
        self.link = lane.link
        self.attempt = LiveContext(lane, MagicMock(spec=Attempt), synthetic(self.data))
        lane.active = self.attempt
        self.addAsyncCleanup(self.attempt.close)
        self.allowed = True

        def authorize(*_args: object) -> bool:
            return self.allowed

        self.enterContext(
            patch.object(self.attempt, "authorized", side_effect=authorize)
        )
        self.handshake = {"ticket": self.attempt.ticket}
        self.auth = {"handle": self.attempt.handle}

    async def invoke(
        self, method: str, args: Frame, instance: str = "current"
    ) -> Frame:
        return await self.attempt.invoke(rpc(method, args, instance))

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

    async def test_reject_foreign_ticket_instance_binding_and_selector(
        self,
    ) -> None:
        for extra in (
            {"ticket": "fake"},
            {"model": "other"},
            {"mode": "invalid"},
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
        self.link.refresh({"service": "ear.processor", "revision": 2, "bindings": []})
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
            "version": "2.0",
            "method": "verify",
            "caller": {"module": NAME, "instance": "current"},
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
        with patch.object(self.attempt, "heartbeat", return_value=True) as renew_lease:
            self.assertEqual(await self.invoke("heartbeat", self.auth), {})
            renew_lease.assert_awaited_once_with()
        self.assertEqual(self.attempt.last_progress, progress)
        with (
            patch.object(self.attempt, "heartbeat", return_value=False),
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

    async def test_premature_completion_closes_attempt(self) -> None:
        await self.open()
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.result())
        self.assertEqual(self.attempt.failure, "invalid-result")
        self.assertFalse(self.attempt.verified)
        with self.assertRaises(Rejected):
            await self.issue()

    async def test_invalid_receipt_after_real_transfer(self) -> None:
        await self.open()
        while self.attempt.position < len(self.data):
            self.assertTrue(await self.redeem(await self.issue()))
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
        with self.assertRaises(Rejected):
            await self.invoke("heartbeat", self.auth)

    async def test_expired_deadline_cannot_extend_lease(self) -> None:
        await self.open()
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


class AudioDatabaseTest(LiveCase):
    def test_first_upload_only_no_automatic_backfill(self) -> None:
        source = metadata(PAYLOAD)
        path = self.upload(meta=source)
        self.enable()
        self.upload(meta=source, status=200)
        self.assertIsNone(self.lane.run.claim(self.db))
        self.assertFalse(
            self.client.get(path, headers=self.headers)
            .raise_for_status()
            .json()["items"]
        )

    def test_wrong_type_format_and_media_are_not_claimed(self) -> None:
        self.enable()
        for extra in (
            {"format": "other.sound.v1"},
            {"media_type": "audio/ogg"},
            {"type": "imu"},
        ):
            source = metadata(PAYLOAD) | extra
            path = self.upload(meta=source)
            self.assertFalse(
                self.client.get(path, headers=self.headers)
                .raise_for_status()
                .json()["items"]
            )
            response = self.client.post(
                API_PREFIX + "/processing",
                headers=self.headers,
                json={
                    "request_id": str(uuid7()),
                    "policy_revision": self.revision(),
                    "raw_data_id": source["id"],
                    "processor": NAME,
                    "retry_processing_id": None,
                },
            )
            self.assertEqual(response.status_code, 422)
        self.assertIsNone(self.lane.run.claim(self.db))

    def test_expired_attempt_no_replay_and_explicit_retry_fences_old_handle(
        self,
    ) -> None:
        old = self.begin()
        ctx = self.context(old)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET lease_until=clock_timestamp()-interval '1 second' WHERE id=%s",
                (old.task.id,),
            )
        self.assertFalse(self.portal.call(ctx.heartbeat))
        with self.assertRaises(Rejected):
            self.lane.source(old)
        self.lane.fail(old, "interrupted")
        self.assertIsNone(self.lane.run.claim(self.db))
        fresh = self.retry(old)
        self.assertFalse(self.portal.call(ctx.heartbeat))
        self.assertFalse(
            complete(
                self.db, self.lane.run, old, [], verified=True, current=lambda: True
            )
        )
        self.lane.fail(old, "interrupted")
        self.assertTrue(self.portal.call(self.context(fresh).heartbeat))
        self.assertTrue(
            complete(
                self.db, self.lane.run, fresh, [], verified=True, current=lambda: True
            )
        )
        task = history(self.db, 1, old.task.id)
        self.assertEqual(
            (task.status, task.result_count, task.attempts), ("succeeded", 0, 2)
        )
