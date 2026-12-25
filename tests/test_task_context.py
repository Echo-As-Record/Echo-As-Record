"""2.0 回调与领取资格。用真实本地窗口、模拟服务和隔离测试库，不运行第三方代码。"""

import asyncio
import hashlib
import io
import socket
import time
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch
from uuid import uuid7

from src.ear_core.database import Database
from src.ear_core.processing.live_context import LiveContext
from src.ear_core.processing.live_tasks import Attempt
from src.ear_core.processing.outcomes import complete, history
from src.ear_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Rejected
from tests.live_support import NAME, PAYLOAD, LiveCase, accept, make_lane, metadata, rpc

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
            patch.object(self.ctx, "validate_rows", return_value=16)
        )
        self.auth = await accept(self.ctx)
        self.receipt = self.auth | {
            "size": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
        }

    async def test_verified_empty_input_still_needs_matching_seal(self) -> None:
        self.assertEqual(
            await self.ctx.invoke(rpc("verify", self.receipt)), {"verified": True}
        )
        part = rpc("stage", self.auth | {"index": 0, "records": [ROW]})
        left, right = await asyncio.gather(self.ctx.invoke(part), self.ctx.invoke(part))
        self.assertEqual(left, right)
        self.validate.assert_called_once_with([ROW])
        self.assertEqual(list(self.root.iterdir()), [])
        body = self.receipt | {"chunks": 1, "count": 1, "receipt": left["receipt"]}
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("complete", body | {"records": []}))
        self.assertTrue(self.ctx.done.is_set())
        self.assertIsNone(self.ctx.rows)
        with self.assertRaises(Rejected):
            await self.ctx.invoke(rpc("complete", body))

    async def test_conflicting_replay_invalidates_whole_attempt(self) -> None:
        await self.ctx.invoke(rpc("stage", self.auth | {"index": 0, "records": [ROW]}))
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                rpc(
                    "stage",
                    self.auth
                    | {"index": 0, "records": [ROW | {"content": "其他结果"}]},
                )
            )
        self.assertEqual(self.ctx.failure, "invalid-result")
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                rpc(
                    "reject",
                    self.auth | {"reason": "invalid-input", "message": "无效输入"},
                )
            )
        self.assertIsNone(self.ctx.refusal)

    async def test_two_simultaneous_terminal_callbacks_only_one_wins(self) -> None:
        replies = await asyncio.gather(
            self.ctx.invoke(rpc("complete", self.receipt | {"records": []})),
            self.ctx.invoke(
                rpc("reject", self.auth | {"reason": "empty", "message": "空输入"})
            ),
            return_exceptions=True,
        )
        self.assertEqual(replies.count({"received": True}), 1)
        self.assertEqual(sum(isinstance(reply, Rejected) for reply in replies), 1)
        self.assertNotEqual(self.ctx.refusal is None, self.ctx.rows is None)

    async def test_failed_start_does_not_release_waiting_callback(self) -> None:
        self.ctx.started.clear()
        pending = asyncio.create_task(
            self.ctx.invoke(rpc("stage", self.auth | {"index": 0, "records": [ROW]}))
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

    def test_revoke_and_reapprove_after_window_issued(self) -> None:
        ctx = self.context(self.attempt)
        auth = self.portal.call(accept, ctx)
        window = self.portal.call(ctx.invoke, rpc("next", auth | {"offset": 0}))
        self.revoke()
        self.enable()
        local, remote = socket.socketpair()
        with local, remote:
            local.setblocking(False)
            remote.sendall(bytes.fromhex(window["key"]))
            source = io.BytesIO(PAYLOAD)
            self.portal.call(ctx.deliver, local, source)
            self.assertEqual(source.tell(), 0)
            self.assertTrue(ctx.closed)
            self.assertEqual(ctx.position, 0)
        self.assertFalse(
            complete(
                self.db,
                self.lane.run,
                self.attempt,
                [],
                verified=True,
                current=lambda: True,
            )
        )

    def test_renewal_has_a_hard_deadline_and_no_algorithm_progress(self) -> None:
        ctx = self.context(self.attempt)
        auth = self.portal.call(accept, ctx)
        ctx.last_progress -= 600
        before = ctx.last_progress
        ctx.deadline = time.monotonic() + 10
        self.assertEqual(self.portal.call(ctx.invoke, rpc("heartbeat", auth)), {})
        self.assertEqual(ctx.last_progress, before)
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT extract(epoch FROM lease_until-clock_timestamp()) AS ttl FROM processing_tasks WHERE id=%s",
                (self.attempt.task.id,),
            ).fetchone()
            assert row
            self.assertTrue(0 < row["ttl"] <= 10)
        ctx.deadline = time.monotonic() - 1
        self.assertFalse(self.portal.call(ctx.heartbeat))
        with self.assertRaises(Rejected):
            self.portal.call(ctx.invoke, rpc("heartbeat", auth))

    def test_invalid_start_does_not_publish(self) -> None:
        with patch.object(self.lane.link, "call", return_value={"accepted": True}):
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
        left_auth = self.portal.call(accept, left)
        right = self.context(second)
        right_auth = self.portal.call(accept, right)
        self.assertNotEqual(left.endpoint, right.endpoint)
        self.assertNotEqual(left.ticket, right.ticket)
        self.assertNotEqual(left_auth, right_auth)
        # 交还槽位后，先前尝试自己的句柄也失效；新尝试不能接受旧句柄。
        for ctx, auth in (
            (left, left_auth),
            (right, left_auth),
            (right, right_auth | {"handle": "other"}),
        ):
            for method, fields in (
                ("next", {"offset": 0}),
                ("complete", {"size": 0, "sha256": "0" * 64, "records": [ROW]}),
            ):
                with self.assertRaises(Rejected):
                    self.portal.call(ctx.invoke, rpc(method, auth | fields))
            self.assertIsNone(ctx.window)
            self.assertFalse(ctx.done.is_set())
        self.assertEqual(self.portal.call(right.invoke, rpc("check", right_auth)), {})

    def test_dispatch_streams_input_and_publishes_sealed_batch(self) -> None:
        async def scenario() -> None:
            async with asyncio.timeout(8), asyncio.TaskGroup() as group:

                async def process(ctx: LiveContext, auth: Frame) -> None:
                    await ctx.started.wait()
                    window = await ctx.invoke(rpc("next", auth | {"offset": 0}))
                    reader, writer = await asyncio.open_unix_connection(
                        "\0" + window["endpoint"]
                    )
                    try:
                        writer.write(bytes.fromhex(window["key"]))
                        await writer.drain()
                        data = await reader.read()
                    finally:
                        writer.close()
                        await writer.wait_closed()
                    self.assertEqual(data, PAYLOAD)
                    part = await ctx.invoke(
                        rpc("stage", auth | {"index": 0, "records": [ROW]})
                    )
                    reply = await ctx.invoke(
                        rpc(
                            "complete",
                            auth
                            | {
                                "size": len(data),
                                "sha256": hashlib.sha256(data).hexdigest(),
                                "chunks": 1,
                                "count": 1,
                                "receipt": part["receipt"],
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
                            ("ear.processor", NAME, "1.0"),
                        ),
                    )
                    ctx = self.lane.active
                    assert ctx
                    self.assertEqual(args, {"ticket": ctx.ticket})
                    fields = await ctx.invoke(rpc("accept", args))
                    group.create_task(process(ctx, {"handle": fields["handle"]}))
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
