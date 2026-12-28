"""4.1 任务通道不接受旧版证明或外部提供的账号/原件选择器。"""

import asyncio
from unittest import IsolatedAsyncioTestCase, mock
from uuid import uuid7

from src.eupho_core.database import Database
from src.eupho_core.processing.live_context import LiveContext, LiveLane
from src.eupho_core.processing.live_tasks import Attempt
from src.eupho_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Link, Rejected
from tests.test_live_tasks import NAME, process, raw


class ContextContractTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        link = Link(asyncio.StreamReader())
        candidate = process()
        link.refresh(
            {
                "service": "eupho.processor",
                "revision": 1,
                "bindings": [
                    {
                        "id": candidate.binding.id,
                        "version": "2.0",
                        "provider": NAME,
                        "provider_version": "2.0.0",
                    }
                ],
            }
        )
        self.valid = True
        lane = LiveLane(mock.Mock(spec=Database), link, candidate, lambda: self.valid)
        source = raw(source_type="phone")
        self.ctx = LiveContext(
            lane,
            mock.Mock(spec=Attempt),
            RawData.model_construct(
                **source.model_dump(), user_id=1, uploaded_at=source.started_at
            ),
        )
        lane.active = self.ctx
        self.addAsyncCleanup(self.ctx.close)
        self.enterContext(mock.patch.object(self.ctx, "authorized", return_value=True))
        self.pipe = mock.MagicMock()
        self.accept = self.enterContext(
            mock.patch.object(link, "accept_pipe", return_value=self.pipe)
        )
        self.caller = {"module": NAME, "instance": str(uuid7())}

    def frame(self, method: str, **args: object) -> Frame:
        return {
            "service": "eupho.task_context",
            "version": "4.1",
            "method": method,
            "caller": self.caller,
            "arguments": args,
        }

    async def test_only_first_valid_callback_pins_instance(self) -> None:
        ctx = self.ctx
        ctx.started.set()
        first = self.frame("open", handle=ctx.handle, pipe_id="p1")
        for wrong in (
            first | {"version": "3.0"},
            self.frame("open", handle=ctx.handle),
            first | {"caller": self.caller | {"module": "lab.other.main"}},
            self.frame("accept", ticket="old"),
            self.frame("check", handle=ctx.handle),
            self.frame("heartbeat", handle=ctx.handle),
            self.frame("open", handle=ctx.handle, user_id=1),
            self.frame("open", handle="wrong"),
        ):
            with self.assertRaises(Rejected):
                await ctx.invoke(wrong)
            self.assertIsNone(ctx.instance)
        await ctx.invoke(first)
        self.assertEqual(ctx.instance, self.caller["instance"])
        failure = self.frame("fail", handle=ctx.handle, reason="interrupted")
        with self.assertRaises(Rejected):
            await ctx.invoke(failure | {"caller": self.caller | {"instance": "other"}})
        self.valid = False
        with self.assertRaises(Rejected):
            await ctx.invoke(failure)

    async def test_reject_closes_outstanding_stream_and_refuses_late_traffic(
        self,
    ) -> None:
        self.ctx.started.set()
        await self.ctx.invoke(self.frame("open", handle=self.ctx.handle, pipe_id="p1"))
        self.pipe.close.assert_not_called()
        self.assertEqual(
            await self.ctx.invoke(
                self.frame(
                    "reject",
                    handle=self.ctx.handle,
                    reason="unsupported",
                    message="不支持该输入。",
                )
            ),
            {"received": True},
        )
        self.pipe.close.assert_called_once_with()
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                self.frame("open", handle=self.ctx.handle, pipe_id="p1")
            )

    async def test_rejection_cannot_smuggle_rows(self) -> None:
        self.ctx.started.set()
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                self.frame(
                    "reject",
                    handle=self.ctx.handle,
                    reason="unsupported",
                    message="不支持该输入。",
                    records=[],
                )
            )
        self.assertEqual(self.ctx.failure, "invalid-result")
        self.assertIsNone(self.ctx.refusal)
