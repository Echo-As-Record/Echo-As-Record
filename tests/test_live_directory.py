"""新角色发现的时序回归。故意打乱探测完成、撤权与替换顺序。"""

import asyncio
from collections import Counter
from collections.abc import Callable
from threading import Event
from unittest import IsolatedAsyncioTestCase, mock

from psycopg.errors import LockNotAvailable

from src.eupho_core.database import Database
from src.eupho_core.processing.capabilities import PROCESSOR_SERVICE, DescribedProcessor
from src.eupho_core.processing.discovery import ProcessorDirectory
from src.tenon_rpc import Frame, Link, Rejected


def provider(name: str, instance: str = "1") -> Frame:
    return {
        "id": name + instance,
        "provider": f"lab.{name}.main",
        "provider_version": "0.1.0",
        "version": "2.0",
    }


def description() -> Frame:
    return {
        "inputs": [{"type": "imu"}],
        "outputs": [{"type": "count", "evidence": "computed"}],
        "formats": [],
    }


class LiveDirectoryTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.link = Link(asyncio.StreamReader())
        self.db = mock.Mock(spec=Database)
        self.admit = self.enterContext(
            mock.patch("src.eupho_core.processing.discovery.admit_processor")
        )
        self.directory = ProcessorDirectory(self.link, self.db)
        self.calls: Counter[str] = Counter()
        self.blocked: dict[str, asyncio.Event] = {}
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.revision = 0
        self.enterContext(mock.patch.object(self.link, "call", side_effect=self.answer))
        self.task = asyncio.create_task(self.directory.run())

    async def asyncTearDown(self) -> None:
        self.link.stopping.set()
        await asyncio.wait_for(self.task, 2)
        self.assertEqual(self.directory.snapshot(), {})

    def update(self, *entries: Frame, service: str = PROCESSOR_SERVICE) -> None:
        self.revision += 1
        self.link.refresh(
            {"service": service, "revision": self.revision, "bindings": list(entries)}
        )

    async def answer(self, binding: str, *_args: object, **_kwargs: object) -> Frame:
        self.calls[binding] += 1
        self.entered.set()
        if binding in self.blocked:
            try:
                await self.blocked[binding].wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                if binding != "late1":
                    raise
                # 模拟已经离开宿主、但尚未被业务层消费的旧回复。
                return description()
        if binding == "reject1":
            raise Rejected()
        if binding == "invalid1":
            return description() | {"role": "processor"}
        return description()

    async def visible(self, *names: str) -> None:
        async with asyncio.timeout(2):
            while True:
                self.directory.changed.clear()
                if set(self.directory.snapshot()) == {
                    f"lab.{name}.main" for name in names
                }:
                    return
                await self.directory.changed.wait()

    async def test_slow_failing_and_invalid_providers_do_not_block_or_reprobe(
        self,
    ) -> None:
        self.blocked["slow1"] = asyncio.Event()
        entries = [provider(k) for k in ("slow", "reject", "invalid", "healthy")]
        self.update(*entries)
        await self.visible("healthy")
        items = self.directory.snapshot()
        items["lab.healthy.main"].description.inputs.clear()
        self.assertEqual(
            len(self.directory.snapshot()["lab.healthy.main"].description.inputs), 1
        )
        self.update(*entries, provider("other"))
        await self.visible("healthy", "other")
        self.assertEqual(
            self.calls, Counter({k["id"]: 1 for k in [*entries, provider("other")]})
        )
        self.blocked["slow1"].set()
        await self.visible("healthy", "other", "slow")

    async def test_remove_immediately_then_reject_late_result(self) -> None:
        self.blocked["late1"] = asyncio.Event()
        self.update(provider("late"))
        await asyncio.wait_for(self.entered.wait(), 2)
        self.update(provider("late", "2"))
        await asyncio.wait_for(self.cancelled.wait(), 2)
        await self.visible("late")
        self.assertEqual(self.directory.snapshot()["lab.late.main"].binding.id, "late2")
        self.update()
        self.assertEqual(self.directory.snapshot(), {})
        await asyncio.wait_for(self.directory.changed.wait(), 2)
        self.assertEqual(self.directory.snapshot(), {})

    async def test_conflicting_role_suppresses_only_that_provider(self) -> None:
        self.update(provider("a"), provider("b"))
        await self.visible("a", "b")
        self.update(provider("a", "app"), service="eupho.app")
        self.assertEqual(set(self.directory.snapshot()), {"lab.b.main"})
        await asyncio.wait_for(self.directory.changed.wait(), 2)
        self.update(service="eupho.app")
        await self.visible("a", "b")
        self.assertEqual(self.calls["b1"], 1)
        self.assertEqual(self.calls["a1"], 2)

    async def test_bounded_probes_stop_on_shutdown(self) -> None:
        candidates = [provider(f"p{i}") for i in range(20)]
        for entry in candidates:
            self.blocked[entry["id"]] = asyncio.Event()
        self.update(*candidates)
        async with asyncio.timeout(2):
            while len(self.calls) < 8:
                self.entered.clear()
                await self.entered.wait()
        self.assertEqual(len(self.calls), 8)
        self.update(provider("fresh"))
        await self.visible("fresh")
        self.assertEqual(len(self.calls), 9)
        self.update(provider("p1", "stop"))
        self.blocked["p1stop"] = asyncio.Event()
        self.entered.clear()
        await asyncio.wait_for(self.entered.wait(), 2)
        self.cancelled.clear()
        self.link.stopping.set()
        await asyncio.wait_for(self.task, 2)
        self.assertTrue(self.cancelled.is_set())
        self.assertEqual(self.directory.snapshot(), {})

    async def test_waiting_admission_invisible_and_superseded_before_commit(
        self,
    ) -> None:
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = Event()
        ended = asyncio.Event()
        checks: list[bool] = []

        def gate(
            db: Database, result: DescribedProcessor, current: Callable[[], bool]
        ) -> None:
            if result.binding.id == "old1":
                loop.call_soon_threadsafe(started.set)
                if not release.wait(3):
                    raise AssertionError("admission never released")
                checks.append(current())
                loop.call_soon_threadsafe(ended.set)
            elif result.binding.id == "conflict1":
                raise ValueError("conflicting format")
            elif result.binding.id == "locked1":
                raise LockNotAvailable()

        self.admit.side_effect = gate
        self.update(
            provider("old"), provider("conflict"), provider("locked"), provider("ok")
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            await self.visible("ok")
            self.update(provider("old", "2"), provider("ok"))
            await self.visible("old", "ok")
        finally:
            release.set()
        await asyncio.wait_for(ended.wait(), 2)
        self.assertEqual(checks, [False])
        self.assertEqual(self.directory.snapshot()["lab.old.main"].binding.id, "old2")

    async def test_shutdown_drains_database_work_before_returning(self) -> None:
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        release = Event()
        checks: list[bool] = []

        def gate(
            db: Database, result: DescribedProcessor, current: Callable[[], bool]
        ) -> None:
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise AssertionError("shutdown did not release worker")
            checks.append(current())

        self.admit.side_effect = gate
        self.update(provider("slowdb"))
        await asyncio.wait_for(entered.wait(), 2)
        self.link.stopping.set()
        try:
            await asyncio.wait_for(self.directory.changed.wait(), 2)
            self.assertFalse(self.task.done())
            self.assertEqual(self.directory.snapshot(), {})
        finally:
            release.set()
        await asyncio.wait_for(self.task, 2)
        self.assertEqual(checks, [False])

    async def test_back_to_back_role_changes_invalidate_even_identical_binding(
        self,
    ) -> None:
        self.update(provider("a"), provider("b"))
        await self.visible("a", "b")
        previous = self.directory.snapshot()
        self.update(provider("a", "app"), service="eupho.app")
        self.update(service="eupho.app")  # 故意不让出事件循环
        self.assertFalse(self.directory.current(previous["lab.a.main"]))
        self.assertTrue(self.directory.current(previous["lab.b.main"]))
        await self.visible("a", "b")
        self.assertNotEqual(
            previous["lab.a.main"].generation,
            self.directory.snapshot()["lab.a.main"].generation,
        )
        self.assertEqual(self.calls["a1"], 2)
        self.assertEqual(self.calls["b1"], 1)
