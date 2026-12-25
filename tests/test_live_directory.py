"""新角色发现的时序回归。故意打乱探测完成、撤权与替换顺序。"""

import asyncio
from collections import Counter
from unittest import IsolatedAsyncioTestCase, mock

from src.ear_core.processing.capabilities import PROCESSOR_SERVICE
from src.ear_core.processing.discovery import ProcessorDirectory
from src.tenon_rpc import Frame, Link, Rejected


def provider(name: str, instance: str = "1") -> Frame:
    return {
        "id": name + instance,
        "provider": f"lab.{name}.main",
        "provider_version": "0.1.0",
        "version": "1.0",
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
        self.directory = ProcessorDirectory(self.link)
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
        self.update(provider("a", "app"), service="ear.app")
        self.assertEqual(set(self.directory.snapshot()), {"lab.b.main"})
        await asyncio.wait_for(self.directory.changed.wait(), 2)
        self.update(service="ear.app")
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
