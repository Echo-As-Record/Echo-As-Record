"""4.1 回调与领取资格。用真实匿名管道、模拟服务和隔离测试库，不运行第三方代码。"""

import asyncio
import hashlib
import io
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch
from uuid import uuid7

from src.eupho_core.database import Database
from src.eupho_core.processing.live_context import LiveContext
from src.eupho_core.processing.live_tasks import Attempt
from src.eupho_core.processing.outcomes import history
from src.eupho_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Rejected
from tests.candidates import complete
from tests.live_support import (
    NAME,
    PAYLOAD,
    LiveCase,
    make_lane,
    metadata,
    pipe_pair,
    rpc,
    started,
)

ROW: Frame = {
    "type": "peak",
    "evidence": "computed",
    "started_at": "2026-12-17T10:00:00Z",
    "ended_at": None,
    "content": "合成结果",
}


class CallbackTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.lane = make_lane(MagicMock(spec=Database), self.root)
        attempt = MagicMock(spec=Attempt)
        attempt.claim_id = uuid7()
        raw = RawData.model_validate(
            metadata(b"") | {"user_id": 1, "uploaded_at": "2026-12-17T10:00:01Z"}
        )
        self.ctx = LiveContext(self.lane, attempt, raw)
        self.lane.active = self.ctx
        self.addAsyncCleanup(self.ctx.close)
        self.enterContext(patch.object(self.ctx, "authorized", return_value=True))
        self.validate = self.enterContext(
            patch.object(self.ctx, "measure", return_value=16)
        )
        self.auth = started(self.ctx)
        self.receipt = self.auth | {
            "size": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
        }

    async def test_empty_input_and_duplicate_contents_are_distinct_emissions(
        self,
    ) -> None:
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("open", self.auth | {"pipe_id": "p1"}))
        part = rpc("emit", self.auth | {"record": ROW})
        for _ in range(2):
            self.assertEqual(await self.ctx.invoke(part), {"received": True})
        self.assertEqual(self.validate.call_count, 2)
        self.assertEqual(list(self.root.iterdir()), [])
        await self.ctx.invoke(rpc("complete", self.receipt))
        assert self.ctx.staged
        self.assertEqual(self.ctx.staged.count, 2)
        with self.assertRaises(Rejected):
            await self.ctx.invoke(part)

    async def test_malformed_emit_invalidates_whole_attempt(self) -> None:
        await self.ctx.invoke(rpc("emit", self.auth | {"record": ROW}))
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("emit", self.auth | {"record": ROW, "index": 1}))
        self.assertEqual(self.ctx.failure, "invalid-result")
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("complete", self.receipt))
        self.assertIsNone(self.ctx.rows)

    async def test_partial_without_locations_or_records_still_seals_input(self) -> None:
        coverage: Frame = {
            "succeeded_units": 1,
            "failed_units": 3,
            "gaps": [],
            "gaps_truncated": False,
        }
        await self.ctx.invoke(rpc("complete", self.receipt | {"coverage": coverage}))
        assert self.ctx.coverage and self.ctx.rows
        self.assertEqual(self.ctx.coverage.model_dump(), coverage)
        self.assertTrue(self.ctx.verified)
        self.assertEqual(self.ctx.rows.count, 0)
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("complete", self.receipt))

    async def test_bad_coverage_cannot_publish_a_staged_prefix(self) -> None:
        await self.ctx.invoke(rpc("emit", self.auth | {"record": ROW}))
        coverage: Frame = {
            "succeeded_units": 1,
            "failed_units": 1,
            "gaps_truncated": False,
            "gaps": [{"start_ms": 0, "end_ms": 1001, "reason": "timeout"}],
        }
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                rpc("complete", self.receipt | {"coverage": coverage})
            )
        self.assertEqual(self.ctx.failure, "invalid-result")
        self.assertIsNone(self.ctx.rows)
        self.assertFalse(self.ctx.verified)
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("complete", self.receipt))

    async def test_partial_cannot_bypass_bad_digest(self) -> None:
        coverage: Frame = {
            "succeeded_units": 1,
            "failed_units": 1,
            "gaps": [],
            "gaps_truncated": False,
        }
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                rpc(
                    "complete",
                    self.receipt | {"coverage": coverage, "sha256": "0" * 64},
                )
            )
        self.assertFalse(self.ctx.verified)
        self.assertIsNone(self.ctx.rows)

    async def test_two_simultaneous_terminal_callbacks_only_one_wins(self) -> None:
        replies = await asyncio.gather(
            self.ctx.invoke(rpc("complete", self.receipt)),
            self.ctx.invoke(
                rpc("reject", self.auth | {"reason": "empty", "message": "空输入"})
            ),
            return_exceptions=True,
        )
        self.assertEqual(replies.count({"received": True}), 1)
        self.assertEqual(sum(isinstance(reply, Rejected) for reply in replies), 1)
        self.assertNotEqual(self.ctx.refusal is None, self.ctx.rows is None)

    async def test_concurrent_first_callbacks_lock_exactly_one_instance(self) -> None:
        args = self.auth | {"record": ROW}
        replies = await asyncio.gather(
            *(self.ctx.invoke(rpc("emit", args, name)) for name in ("left", "right")),
            return_exceptions=True,
        )
        self.assertEqual(sum(isinstance(r, Rejected) for r in replies), 1)
        self.assertEqual(sum(isinstance(r, dict) for r in replies), 1)
        self.assertIn(self.ctx.instance, ("left", "right"))
        self.validate.assert_called_once_with(ROW)

    async def test_failed_start_does_not_release_waiting_callback(self) -> None:
        self.ctx.started.clear()
        pending = asyncio.create_task(
            self.ctx.invoke(rpc("emit", self.auth | {"record": ROW}))
        )
        await asyncio.sleep(0)
        self.assertFalse(pending.done())
        await self.ctx.close()
        with self.assertRaises(Rejected):
            await pending
        self.validate.assert_not_called()
        self.assertIsNone(self.ctx.staged)


class LiveCallbackTest(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.attempt = self.begin()
        self.reader, self.writer = self.portal.call(pipe_pair)
        self.addCleanup(self.portal.call, self.reader.close)
        self.addCleanup(self.portal.call, self.writer.close)
        self.enterContext(
            patch.object(self.lane.link, "accept_pipe", return_value=self.writer)
        )

    def test_original_attempt_can_read_and_commit_after_revocation(self) -> None:
        ctx = self.context(self.attempt)
        auth = self.portal.call(started, ctx)
        self.portal.call(ctx.invoke, rpc("open", auth | {"pipe_id": "p1"}))
        self.revoke()
        self.portal.call(ctx.deliver, io.BytesIO(PAYLOAD))
        self.assertEqual(self.portal.call(self.reader.read, len(PAYLOAD)), PAYLOAD)
        self.assertEqual(self.portal.call(self.reader.read, 1), b"")
        self.portal.call(ctx.invoke, rpc("emit", auth | {"record": ROW}))
        self.portal.call(
            ctx.invoke,
            rpc(
                "complete",
                auth
                | {
                    "size": len(PAYLOAD),
                    "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
                },
            ),
        )
        self.assertTrue(ctx.commit())
        self.assertEqual(history(self.db, 1, self.attempt.task.id).status, "succeeded")

    def test_deadline_is_fixed_and_does_not_need_renewal(self) -> None:
        ctx = self.context(self.attempt)
        auth = self.portal.call(started, ctx)
        with self.db.connect() as conn:

            def expiry():
                row = conn.execute(
                    "SELECT lease_until,extract(epoch FROM lease_until-clock_timestamp()) AS ttl FROM processing_tasks WHERE id=%s",
                    (self.attempt.task.id,),
                ).fetchone()
                assert row
                return row

            before = expiry()
            self.assertTrue(1750 < before["ttl"] <= 1800)
            self.portal.call(ctx.invoke, rpc("open", auth | {"pipe_id": "p1"}))
            self.assertEqual(expiry()["lease_until"], before["lease_until"])
        ctx.deadline = time.monotonic() - 1
        with self.assertRaises(Rejected):
            self.portal.call(ctx.invoke, rpc("fail", auth | {"reason": "interrupted"}))

    def test_invalid_start_does_not_publish(self) -> None:
        with patch.object(self.lane.link, "call", return_value={"accepted": 1}):
            self.portal.call(self.lane.dispatch, self.attempt)
        self.assertIsNone(self.lane.active)
        task = history(self.db, 1, self.attempt.task.id)
        self.assertEqual((task.status, task.failure), ("failed", "invalid-result"))

    def test_two_sources_same_account_cannot_swap_credentials(self) -> None:
        self.upload(b"second source")
        second = self.take()
        self.assertEqual(second.user_id, self.attempt.user_id)
        self.assertNotEqual(second.task.raw_data_id, self.attempt.task.raw_data_id)
        swapped = replace(
            self.attempt,
            task=self.attempt.task.model_copy(
                update={"raw_data_id": second.task.raw_data_id}
            ),
        )
        for stale in (
            swapped,
            replace(self.attempt, user_id=2),
            replace(self.attempt, run_id=uuid7()),
        ):
            with self.assertRaises(Rejected):
                self.lane.source(stale)
            self.assertFalse(
                complete(
                    self.db,
                    self.lane.run,
                    stale,
                    [],
                    verified=True,
                    current=lambda: True,
                )
            )
        left = self.context(self.attempt)
        left_auth = self.portal.call(started, left)
        right = self.context(second)
        right_auth = self.portal.call(started, right)
        self.assertNotEqual(left.handle, right.handle)
        self.assertNotEqual(left_auth, right_auth)
        # 交还槽位后，先前尝试自己的句柄也失效；新尝试不能接受旧句柄。
        for ctx, auth in (
            (left, left_auth),
            (right, left_auth),
            (right, right_auth | {"handle": "other"}),
        ):
            for method, fields in (
                ("open", {"pipe_id": "p1"}),
                ("complete", {"size": 0, "sha256": "0" * 64}),
            ):
                with self.assertRaises(Rejected):
                    self.portal.call(ctx.invoke, rpc(method, auth | fields))
            self.assertIsNone(ctx.pipe)
            self.assertFalse(ctx.done.is_set())
        self.assertIn(
            "size",
            self.portal.call(right.invoke, rpc("open", right_auth | {"pipe_id": "p1"})),
        )

    def test_dispatch_streams_input_and_publishes_sealed_batch(self) -> None:
        # 上传上限只管新收件，不得阻断已存原件的处理。
        with self.db.connect() as conn:
            conn.execute("UPDATE admin_settings SET max_upload_bytes = 1")

        async def scenario() -> None:
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:

                async def process(ctx: LiveContext, auth: Frame) -> None:
                    await ctx.started.wait()
                    await ctx.invoke(rpc("open", auth | {"pipe_id": "p1"}))
                    data = await self.reader.read(len(PAYLOAD))
                    self.assertEqual(await self.reader.read(1), b"")
                    self.assertEqual(data, PAYLOAD)
                    await ctx.invoke(rpc("emit", auth | {"record": ROW}))
                    reply = await ctx.invoke(
                        rpc(
                            "complete",
                            auth
                            | {
                                "size": len(data),
                                "sha256": hashlib.sha256(data).hexdigest(),
                            },
                        )
                    )
                    self.assertEqual(reply, {"received": True})

                async def start(
                    binding: str,
                    method: str,
                    args: Frame,
                    *,
                    target: tuple[str, str, str],
                ) -> Frame:
                    self.assertEqual(
                        (binding, method, target),
                        (
                            self.lane.entry.binding.id,
                            "start",
                            ("eupho.processor", NAME, "2.0"),
                        ),
                    )
                    ctx = self.lane.active
                    assert ctx
                    self.assertEqual(
                        args, {"handle": ctx.handle, "input": ctx.metadata()}
                    )
                    group.create_task(process(ctx, {"handle": args["handle"]}))
                    return {"accepted": True}

                with patch.object(self.lane.link, "call", side_effect=start):
                    await self.lane.dispatch(self.attempt)

        self.portal.call(scenario)
        self.assertIsNone(self.lane.active)
        task = history(self.db, 1, self.attempt.task.id)
        self.assertEqual((task.status, task.result_count), ("succeeded", 1))
        with self.db.connect() as conn:
            records = conn.execute(
                "SELECT raw_data_id, content FROM records WHERE user_id=1 AND processing_id=%s",
                (task.id,),
            ).fetchall()
        self.assertEqual(
            records, [{"raw_data_id": task.raw_data_id, "content": ROW["content"]}]
        )
