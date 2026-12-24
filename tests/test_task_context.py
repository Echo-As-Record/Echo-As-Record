"""通用执行资格：真实数据库与受控 RPC / 文件句柄，不加载第三方代码。"""

import asyncio
import hashlib
import io
import socket
import time
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid7

from src.ear_core.modules.catalog import change_access, lookup
from src.ear_core.modules.installation import register_processor
from src.ear_core.modules.models import AccessChange
from src.ear_core.processing.context import TaskContext, TaskLane
from src.ear_core.processing.registry import TASK_SERVICE, executable_registrations
from src.ear_core.processing.worker import (
    authorized_source,
    claim_next,
    finish,
    renew,
    task_authorized,
)
from src.tenon_rpc import Frame, Link, Rejected
from tests.test_processor_delivery import proof, staged
from tests.test_raw_api import SAMPLE, UploadCase, capture


class TaskContextTest(UploadCase):
    def setUp(self) -> None:
        super().setUp()
        package = staged(self.base)
        self.proof = proof(package)
        self.installation, _ = register_processor(self.db, package)
        (self.registration,) = executable_registrations(self.db)
        self.processor = self.registration.processor
        self.enable(True)
        self.put(self.data).raise_for_status()
        stale = replace(self.registration, revision=uuid7())
        self.assertIsNone(claim_next(self.db, self.processor.id, expected=stale))
        claim = claim_next(self.db, self.processor.id, expected=self.registration)
        assert claim is not None
        self.claim = claim
        raw = authorized_source(self.db, claim)
        assert raw is not None
        self.raw = raw

    def enable(self, enabled: bool) -> None:
        entry = lookup(self.db, 1, self.installation)
        change_access(
            self.db,
            1,
            self.installation,
            AccessChange(
                enabled=enabled,
                base_policy_revision=entry.policy_revision,
                granted_permissions=[],
            ),
        )

    def context(self) -> TaskContext:
        link = Link(asyncio.StreamReader(), "demo.processor", "demo.conversation.main")
        p = self.processor
        link.refresh(
            {
                "service": p.service,
                "revision": 1,
                "bindings": [{"provider": p.id, "version": "1.2", "id": "binding"}],
            }
        )
        lane = TaskLane(self.db, link, p)
        return lane.context(self.claim, "binding", self.raw)

    def request(self, method: str, args: Frame, instance: str = "one") -> Frame:
        return {
            "service": TASK_SERVICE,
            "version": "1.0",
            "caller": {"module": self.processor.id, "instance": instance},
            "method": method,
            "arguments": args,
        }

    async def accept(self, ctx: TaskContext) -> Frame:
        reply = await ctx.invoke(
            self.request("accept", {"ticket": ctx.ticket, "proof": self.proof})
        )
        self.assertEqual(
            set(reply),
            {
                "handle",
                "file_size_bytes",
                "started_at",
                "ended_at",
                "timezone",
                "type",
                "format",
                "media_type",
            },
        )
        ctx.started.set()
        return {"handle": reply["handle"]}

    def test_identity_delivery_and_one_shot(self) -> None:
        self.assertTrue(task_authorized(self.db, self.claim, self.proof))
        self.assertFalse(
            task_authorized(
                self.db,
                replace(self.claim, delivery=(self.installation, uuid7())),
                self.proof,
            )
        )

        async def run() -> None:
            ctx = self.context()
            ticket = {"ticket": ctx.ticket, "proof": self.proof}
            base = self.request("accept", ticket)
            for bad in (
                base | {"caller": {"module": "lab.wrong.main", "instance": "one"}},
                base | {"service": "ear.processing"},
                base | {"version": "2.0"},
                self.request("accept", ticket | {"proof": "0" * 64}),
                self.request("accept", ticket | {"source": "other"}),
            ):
                with self.assertRaises(Rejected):
                    await ctx.invoke(bad)
            auth = await self.accept(ctx)
            for bad in (
                base,
                self.request("check", auth, "two"),
                self.request("check", auth | {"user_id": 1}),
                self.request("recognize", auth),
                self.request("next", auth | {"offset": True}),
            ):
                with self.assertRaises(Rejected):
                    await ctx.invoke(bad)
            # 即使宿主选到了 1.1 提供者，1.0 处理器仍然只能使用原来的方法集合。
            with self.assertRaises(Rejected):
                await ctx.invoke(
                    self.request("stage", auth | {"index": 0, "records": [{}]})
                    | {"version": "1.1"}
                )
            self.assertIsNone(ctx.staged)
            self.assertEqual(await ctx.invoke(self.request("check", auth)), {})
            ctx.link.refresh(
                {"service": self.processor.service, "revision": 2, "bindings": []}
            )
            self.assertFalse(ctx.current())
            with self.assertRaises(Rejected):
                await ctx.invoke(self.request("heartbeat", auth))

        asyncio.run(run())

    def test_revoke_after_window_issued(self) -> None:
        async def run() -> None:
            ctx = self.context()
            auth = await self.accept(ctx)
            window = await ctx.invoke(self.request("next", auth | {"offset": 0}))
            self.enable(False)
            self.enable(True)
            local, remote = socket.socketpair()
            with local, remote:
                local.setblocking(False)
                remote.sendall(bytes.fromhex(window["key"]))
                source = io.BytesIO(SAMPLE)
                await ctx.deliver(local, source)
                self.assertEqual(source.tell(), 0)
                self.assertTrue(ctx.closed)
                self.assertEqual(ctx.position, 0)
            self.assertFalse(finish(self.db, self.claim, []))

        asyncio.run(run())

    def test_renewal_has_a_hard_deadline_and_no_algorithm_progress(self) -> None:
        async def run() -> None:
            ctx = self.context()
            auth = await self.accept(ctx)
            ctx.last_progress -= 600
            ctx.deadline = time.monotonic() + 10
            self.assertEqual(await ctx.invoke(self.request("heartbeat", auth)), {})
            with self.db.connect() as conn:
                row = conn.execute(
                    "SELECT extract(epoch FROM lease_until-clock_timestamp()) AS ttl FROM processing_tasks WHERE id=%s",
                    (self.claim.task.id,),
                ).fetchone()
                assert row
                self.assertTrue(0 < row["ttl"] <= 10)
            ctx.deadline = time.monotonic() - 1
            self.assertFalse(renew(self.db, self.claim, lambda: True, ctx.deadline))
            with self.assertRaises(Rejected):
                await ctx.invoke(self.request("heartbeat", auth))
            self.assertFalse(finish(self.db, self.claim, [], ctx.current))

        asyncio.run(run())

    def test_non_consumed_input_cannot_complete(self) -> None:
        async def run() -> None:
            ctx = self.context()
            auth = await self.accept(ctx)
            with self.assertRaises(Rejected):
                await ctx.invoke(
                    self.request(
                        "complete",
                        auth
                        | {
                            "size": len(SAMPLE),
                            "sha256": hashlib.sha256(SAMPLE).hexdigest(),
                            "records": [],
                        },
                    )
                )
            self.assertEqual(ctx.failure, "invalid-result")
            self.assertIsNone(ctx.rows)

        asyncio.run(run())

    def test_invalid_start_does_not_publish(self) -> None:
        async def run() -> None:
            ctx = self.context()
            lane = TaskLane(self.db, ctx.link, self.processor)
            with patch.object(ctx.link, "call", return_value={"accepted": True}):
                await lane.dispatch(self.claim, "binding")
            self.assertIsNone(lane.active)
            with self.db.connect() as conn:
                task = conn.execute(
                    "SELECT status,failure FROM processing_tasks WHERE id=%s",
                    (self.claim.task.id,),
                ).fetchone()
                self.assertEqual(
                    task, {"status": "failed", "failure": "invalid-result"}
                )

        asyncio.run(run())

    def test_two_sources_same_account_cannot_swap_credentials(self) -> None:
        payload = b"second source"
        self.put(capture(payload), payload).raise_for_status()
        second = claim_next(self.db, self.processor.id, expected=self.registration)
        assert second is not None
        raw = authorized_source(self.db, second)
        assert raw is not None
        self.assertEqual(second.user_id, self.claim.user_id)
        self.assertNotEqual(raw.id, self.raw.id)
        swapped = replace(
            self.claim, task=self.claim.task.model_copy(update={"raw_data_id": raw.id})
        )
        self.assertFalse(task_authorized(self.db, swapped, self.proof))
        self.assertIsNone(authorized_source(self.db, swapped))
        self.assertFalse(finish(self.db, swapped, []))

        async def run() -> None:
            left = self.context()
            right = TaskContext(
                self.db, left.link, second, "binding", raw, self.processor
            )
            first_access, second_access = await asyncio.gather(
                self.accept(left), self.accept(right)
            )
            for ctx, other in ((left, second_access), (right, first_access)):
                with self.assertRaises(Rejected):
                    await ctx.invoke(self.request("next", other | {"offset": 0}))
                with self.assertRaises(Rejected):
                    await ctx.invoke(
                        self.request(
                            "complete",
                            other | {"size": 0, "sha256": "0" * 64, "records": []},
                        )
                    )
                self.assertIsNone(ctx.window)
                self.assertFalse(ctx.done.is_set())
            self.assertNotEqual(left.endpoint, right.endpoint)
            self.assertNotEqual(first_access, second_access)

        asyncio.run(run())
