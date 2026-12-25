"""2.0 任务通道不接受旧版证明或外部提供的账号/原件选择器。"""

import asyncio
from unittest import IsolatedAsyncioTestCase, mock
from uuid import uuid7

from src.ear_core.database import Database
from src.ear_core.processing.live_context import LiveContext, LiveLane
from src.ear_core.processing.live_tasks import Attempt
from src.ear_core.raw_data.models import RawData
from src.tenon_rpc import Frame, Link, Rejected
from tests.test_live_tasks import NAME, process, raw


class ContextContractTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        link = Link(asyncio.StreamReader())
        candidate = process()
        link.refresh(
            {
                "service": "ear.processor",
                "revision": 1,
                "bindings": [
                    {
                        "id": candidate.binding.id,
                        "version": "1.0",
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
        self.caller = {"module": NAME, "instance": str(uuid7())}

    def frame(self, method: str, **args: object) -> Frame:
        return {
            "service": "ear.task_context",
            "version": "2.0",
            "method": method,
            "caller": self.caller,
            "arguments": args,
        }

    async def test_accept_once_only_from_correct_binding_and_no_extra_fields(
        self,
    ) -> None:
        accept = self.frame("accept", ticket=self.ctx.ticket)
        for wrong in [
            accept | {"version": "1.1"},
            accept | {"caller": self.caller | {"module": "lab.other.main"}},
            self.frame("accept", ticket=self.ctx.ticket, proof="0" * 64),
            self.frame("accept", ticket=self.ctx.ticket, user_id=1),
            self.frame("accept", ticket="changed"),
        ]:
            with self.assertRaises(Rejected):
                await self.ctx.invoke(wrong)
        fields = await self.ctx.invoke(accept)
        self.assertEqual(
            set(fields),
            {
                "handle",
                "file_size_bytes",
                "type",
                "format",
                "media_type",
                "started_at",
                "ended_at",
                "timezone",
            },
        )
        with self.assertRaises(Rejected):
            await self.ctx.invoke(accept)
        self.ctx.started.set()
        check = self.frame("check", handle=fields["handle"])
        self.assertEqual(await self.ctx.invoke(check), {})
        with self.assertRaises(Rejected):
            await self.ctx.invoke(
                check | {"caller": self.caller | {"instance": "different"}}
            )
        self.valid = False
        with self.assertRaises(Rejected):
            await self.ctx.invoke(check)

    async def test_reject_closes_outstanding_window_and_refuses_late_traffic(
        self,
    ) -> None:
        await self.ctx.invoke(self.frame("accept", ticket=self.ctx.ticket))
        self.ctx.started.set()
        await self.ctx.invoke(self.frame("next", handle=self.ctx.handle, offset=0))
        self.assertIsNotNone(self.ctx.window)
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
        self.assertIsNone(self.ctx.window)
        with self.assertRaises(Rejected):
            await self.ctx.invoke(self.frame("check", handle=self.ctx.handle))

    async def test_rejection_cannot_smuggle_rows(self) -> None:
        await self.ctx.invoke(self.frame("accept", ticket=self.ctx.ticket))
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
