"""转写受控原件流回归。匿名管道测试不依赖 Docker，数据库用例复用隔离上传夹具。"""

import asyncio
import io
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid7

from src.eupho_core.common import API_PREFIX
from src.eupho_core.database import Database
from src.eupho_core.processing.context import BLOCK_SIZE
from src.eupho_core.processing.live_context import LiveContext
from src.eupho_core.processing.live_tasks import Attempt, LiveRun
from src.eupho_core.processing.outcomes import history
from src.eupho_core.processing.registry import TASK_SERVICE
from src.eupho_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Rejected
from tests.candidates import complete
from tests.live_support import (
    NAME,
    PAYLOAD,
    LiveCase,
    candidate,
    make_lane,
    metadata,
    pipe_pair,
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
        self.data = bytes(range(256)) * 8192 + b"!!!"
        self.stream = io.BytesIO(self.data)
        root = Path(self.enterContext(TemporaryDirectory()))
        lane = make_lane(MagicMock(spec=Database), root)
        self.link = lane.link
        self.attempt = LiveContext(
            lane,
            MagicMock(spec=Attempt, claim_id=uuid7(), settings=None),
            synthetic(self.data),
        )
        lane.active = self.attempt
        self.addAsyncCleanup(self.attempt.close)
        self.allowed = True
        self.reader, self.writer = pipe_pair()
        self.addCleanup(self.reader.close)
        self.addCleanup(self.writer.close)
        self.accept = self.enterContext(
            patch.object(self.link, "accept_pipe", return_value=self.writer)
        )

        def authorize(*_args: object) -> bool:
            return self.allowed

        self.enterContext(
            patch.object(self.attempt, "authorized", side_effect=authorize)
        )
        self.auth = {"handle": self.attempt.handle}

    async def invoke(
        self, method: str, args: Frame, instance: str = "current"
    ) -> Frame:
        return await self.attempt.invoke(rpc(method, args, instance))

    async def open(self) -> None:
        reply = self.attempt.metadata()
        self.assertEqual(
            set(reply),
            {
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
        return await self.invoke("open", self.auth | {"pipe_id": "p1"})

    async def redeem(self, channel: Frame) -> bytes:
        self.assertEqual(channel, {"size": len(self.data)})
        chunks: list[bytes] = []
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            tasks.create_task(self.attempt.deliver(self.stream))
            while data := await self.reader.read(11713):
                chunks.append(data)
        return b"".join(chunks)

    def receipt(self) -> Frame:
        return self.auth | {
            "size": len(self.data),
            "sha256": self.attempt.raw.sha256,
        }

    def result(self) -> Frame:
        return self.receipt()

    async def test_reject_foreign_handle_instance_binding_and_selector(self) -> None:
        await self.open()
        for extra in (
            {"pipe_id": ""},
            {"pipe_id": 1},
            {"offset": 0},
            {"user_id": 1},
            {"raw_data_id": str(uuid7())},
            {"path": "test"},
            {"handle": "fake"},
        ):
            with self.assertRaises(Rejected):
                await self.invoke("open", self.auth | {"pipe_id": "p1"} | extra)
        self.accept.assert_not_awaited()
        self.assertIsNone(self.attempt.instance)
        await self.redeem(await self.issue())
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.receipt(), "other")
        self.link.refresh({"service": "eupho.processor", "revision": 2, "bindings": []})
        with self.assertRaises(Rejected):
            await self.issue()

    async def test_redeem_only_once_in_order_and_empty_candidate(self) -> None:
        await self.open()
        channel = await self.issue()
        with self.assertRaises(Rejected):
            await self.issue()
        self.accept.assert_awaited_once_with(
            "p1",
            caller={"module": NAME, "instance": "current"},
            service=TASK_SERVICE,
            version="4.0",
            direction="receive",
        )
        self.assertEqual(channel["size"], len(self.data))
        with (
            patch.object(self.stream, "read", wraps=self.stream.read) as reads,
            patch.object(self.attempt, "authorized", return_value=True) as active,
        ):
            self.assertEqual(await self.redeem(channel), self.data)
            self.assertGreater(reads.call_count, 1)
            self.assertTrue(
                all(0 < c.args[0] <= BLOCK_SIZE for c in reads.call_args_list)
            )
            active.assert_called_once_with()
        self.assertEqual(await self.redeem(channel), b"")
        with self.assertRaises(Rejected):
            await self.issue()
        for obsolete in ("decode", "recognize", "window"):
            with self.assertRaises(Rejected):
                await self.invoke(obsolete, self.auth)
        self.assertEqual(
            await self.invoke("complete", self.result()), {"received": True}
        )
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.result())
        assert self.attempt.rows is not None
        self.assertEqual(self.attempt.rows.count, 0)

    async def test_decode_needs_correct_route_and_matching_digest(self) -> None:
        await self.open()
        await self.redeem(await self.issue())
        request: Frame = {
            "service": TASK_SERVICE,
            "version": "4.0",
            "method": "complete",
            "caller": {"module": NAME, "instance": "current"},
            "arguments": self.receipt(),
        }
        for wrong in (
            {"service": "lab.processing"},
            {"caller": {"module": "lab.other.main", "instance": "current"}},
        ):
            with self.assertRaises(Rejected):
                await self.attempt.invoke(request | wrong)
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.receipt() | {"sha256": "0" * 64})
        self.assertTrue(self.attempt.closed)
        self.assertFalse(self.attempt.verified)

    async def test_confirmed_but_silent_attempt_expires_without_database_polling(
        self,
    ) -> None:
        ctx = self.attempt
        ctx.deadline = time.monotonic() + 0.15
        with (
            patch.object(self.link, "call", return_value={"accepted": True}),
            patch.object(ctx, "authorized") as check,
            self.assertRaises(Rejected),
        ):
            async with asyncio.timeout(2):
                await ctx.transfer(self.stream)
        check.assert_not_called()
        self.assertTrue(ctx.started.is_set())
        self.assertIsNone(ctx.instance)

    async def test_failed_accept_aborts_and_cannot_reopen(self) -> None:
        await self.open()
        self.accept.side_effect = ValueError("wrong pipe identity or direction")
        with self.assertRaises(Rejected):
            await self.issue()
        self.assertEqual(self.attempt.failure, "interrupted")
        self.assertIsNone(self.attempt.instance)
        with self.assertRaises(Rejected):
            await self.issue()
        self.accept.assert_awaited_once()

    async def test_lost_binding_during_accept_closes_late_endpoint(self) -> None:
        await self.open()

        def invalidate(*args: object, **kwargs: object):
            self.link.refresh(
                {"service": "eupho.processor", "revision": 2, "bindings": []}
            )
            return self.writer

        self.accept.side_effect = invalidate
        with self.assertRaises(Rejected):
            await self.issue()
        self.assertEqual(await self.reader.read(1), b"")
        self.assertEqual(self.stream.tell(), 0)

    async def test_retired_callbacks_never_pin_or_renew(self) -> None:
        await self.open()
        deadline = self.attempt.deadline
        for method in ("accept", "heartbeat", "check", "next", "verify", "stage"):
            with self.assertRaises(Rejected):
                await self.invoke(method, self.auth)
        self.assertEqual(self.attempt.deadline, deadline)
        self.assertIsNone(self.attempt.instance)

    async def test_invalidated_attempt_between_issue_and_redemption(self) -> None:
        await self.open()
        channel = await self.issue()
        self.allowed = False
        self.assertEqual(await self.redeem(channel), b"")
        self.assertEqual(self.stream.tell(), 0)
        self.assertTrue(self.attempt.closed)

    async def test_invalidated_attempt_while_reading_rechecks_before_write(
        self,
    ) -> None:
        await self.open()
        channel = await self.issue()
        read = self.stream.read

        def lose_binding(n: int) -> bytes:
            self.link.refresh(
                {"service": "eupho.processor", "revision": 2, "bindings": []}
            )
            return read(n)

        with patch.object(self.stream, "read", side_effect=lose_binding):
            self.assertEqual(await self.redeem(channel), b"")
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
        self.assertEqual(await self.redeem(await self.issue()), self.data)
        for extra in (
            {"size": 1},
            {"sha256": "0" * 64},
            {"records": "invalid"},
            {"user_id": 1},
        ):
            with self.assertRaises((ValueError, TypeError)):
                self.attempt.validate(self.result() | extra)

    async def test_cancelled_accept_cannot_retry(self) -> None:
        await self.open()
        self.accept.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.issue()
        self.assertEqual(self.attempt.failure, "interrupted")
        with self.assertRaises(Rejected):
            await self.issue()

    async def test_expired_deadline_cannot_extend_lease(self) -> None:
        await self.open()
        self.attempt.deadline = time.monotonic() - 1
        self.assertFalse(self.attempt.current())
        with self.assertRaises(Rejected):
            await self.issue()

    async def test_short_source_fails_entire_attempt(self) -> None:
        await self.open()
        channel = await self.issue()
        self.stream = io.BytesIO(b"truncated")
        self.assertEqual(await self.redeem(channel), b"")
        self.assertTrue(self.attempt.closed)
        self.assertIsNone(self.attempt.rows)

    async def test_closed_peer_cannot_retry_channel(self) -> None:
        await self.open()
        await self.issue()
        self.reader.close()
        await self.attempt.deliver(self.stream)
        self.assertEqual(self.attempt.position, 0)
        with self.assertRaises(Rejected):
            await self.issue()
        self.assertTrue(self.attempt.closed)

    async def test_slow_consumer_stalls_without_buffering_entire_file(self) -> None:
        await self.open()
        await self.issue()
        with patch("src.eupho_core.processing.context.BLOCK_TIMEOUT", 0.2):
            async with asyncio.timeout(2):
                await self.attempt.deliver(self.stream)
        self.assertLessEqual(self.stream.tell(), 2 * BLOCK_SIZE)
        self.assertEqual(self.attempt.failure, "interrupted")
        self.assertIsNone(self.attempt.pipe)

    async def test_midstream_disconnect_is_not_resumable(self) -> None:
        await self.open()
        await self.issue()
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            group.create_task(self.attempt.deliver(self.stream))
            self.assertTrue(await self.reader.read(4096))
            self.reader.close()
        self.assertEqual(self.attempt.failure, "interrupted")
        self.assertLess(self.attempt.position, len(self.data))
        with self.assertRaises(Rejected):
            await self.issue()
        with self.assertRaises(Rejected):
            await self.invoke("complete", self.result())

    async def test_only_one_concurrent_open_can_accept(self) -> None:
        await self.open()
        results = await asyncio.gather(
            self.issue(), self.issue(), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(x, Rejected) for x in results), 1)
        (channel,) = (x for x in results if isinstance(x, dict))
        self.assertEqual(await self.redeem(channel), self.data)

    async def test_transfer_cancellation_closes_blocked_writer(self) -> None:
        ctx = self.attempt
        with patch.object(self.link, "call", return_value={"accepted": True}):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                transfer = tasks.create_task(ctx.transfer(self.stream))
                await ctx.started.wait()
                await self.issue()
                self.assertTrue(await self.reader.read(1))
                transfer.cancel()
            self.assertTrue(transfer.cancelled())
            self.assertIsNone(ctx.pipe)
            self.assertEqual(ctx.failure, "interrupted")
            self.assertLess(ctx.position, len(self.data))

    async def test_delivery_check_failure_wakes_dispatch(self) -> None:
        ctx = self.attempt
        with (
            patch.object(self.link, "call", return_value={"accepted": True}),
            patch.object(
                ctx, "authorized", side_effect=[True, RuntimeError("failed check")]
            ),
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                tasks.create_task(ctx.transfer(self.stream))
                await ctx.started.wait()
                await self.issue()
                self.assertEqual(await self.reader.read(1), b"")
        self.assertEqual(ctx.failure, "interrupted")
        self.assertEqual(ctx.position, 0)

    async def test_single_pipe_reads_whole_file_then_writer_closes(
        self,
    ) -> None:
        ctx = self.attempt
        with patch.object(self.link, "call", return_value={"accepted": True}):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                tasks.create_task(ctx.transfer(self.stream))
                await ctx.started.wait()
                self.assertEqual(await self.issue(), {"size": len(self.data)})
                count = 0
                while part := await self.reader.read(11713):
                    self.assertEqual(part, self.data[count : count + len(part)])
                    count += len(part)
                self.assertEqual(count, len(self.data))
                self.assertIsNone(ctx.pipe)
                with self.assertRaises(Rejected):
                    await self.issue()
                self.assertEqual(
                    await self.invoke("complete", self.result()), {"received": True}
                )

    async def test_reject_is_not_blocked_by_backpressure(self) -> None:
        await self.open()
        await self.issue()
        async with asyncio.timeout(2), asyncio.TaskGroup() as group:
            group.create_task(self.attempt.deliver(self.stream))
            self.assertTrue(await self.reader.read(1024))
            await self.invoke(
                "reject", self.auth | {"reason": "unsupported", "message": "无法解析"}
            )
        self.assertIsNotNone(self.attempt.refusal)
        self.assertIsNone(self.attempt.failure)
        self.assertLess(self.attempt.position, len(self.data))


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
        self.assertFalse(ctx.authorized())
        with self.assertRaises(Rejected):
            self.lane.source(old)
        self.lane.fail(old, "interrupted")
        self.assertIsNone(self.lane.run.claim(self.db))
        fresh = self.retry(old)
        self.assertFalse(ctx.authorized())
        self.assertFalse(
            complete(
                self.db, self.lane.run, old, [], verified=True, current=lambda: True
            )
        )
        self.lane.fail(old, "interrupted")
        self.assertTrue(self.context(fresh).authorized())
        self.assertTrue(
            complete(
                self.db, self.lane.run, fresh, [], verified=True, current=lambda: True
            )
        )
        task = history(self.db, 1, old.task.id)
        self.assertEqual(
            (task.status, task.result_count, task.attempts), ("succeeded", 0, 2)
        )
