"""在真实事务等待期间注入换绑，拖延的准入不得发布旧资格。"""

import asyncio
from collections.abc import Callable
from threading import Event
from unittest.mock import patch

from src.ear_core.database import Database
from src.ear_core.processing.capabilities import DescribedProcessor
from src.ear_core.processing.consent_migration import migrate_processor_grants
from src.ear_core.processing.consents import admit_processor
from src.ear_core.processing.discovery import ProcessorDirectory
from src.ear_core.records.storage import read_format
from src.tenon_rpc import Link
from tests import support
from tests.test_capabilities import READING, example_description
from tests.test_live_directory import provider


class ProcessorAdmissionTest(support.DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        with self.db.connect() as conn:
            migrate_processor_grants(conn)

    def test_old_probe_cannot_publish_or_leave_formats_after_binding_loss(self) -> None:
        asyncio.run(self.exercise())

    async def exercise(self) -> None:
        link = Link(asyncio.StreamReader())
        directory = ProcessorDirectory(link, self.db)
        loop = asyncio.get_running_loop()
        blocked = asyncio.Event()
        finished = asyncio.Event()
        release = Event()
        conflict = asyncio.Event()

        def receive(binding: str, *_args: object, **_kw: object) -> object:
            if binding == "bad1":
                reply = example_description("lab.a.v1", READING)
                reply["formats"][-1]["template"] = "另一模板 {count}"
                return reply
            if binding == "slow1":
                return example_description("lab.pending.v1")
            return example_description(READING)

        def apply(
            db: Database, entry: DescribedProcessor, current: Callable[[], bool]
        ) -> None:
            def check() -> bool:
                if entry.binding.id == "slow1":
                    loop.call_soon_threadsafe(blocked.set)
                    if not release.wait(4):
                        raise AssertionError("blocked during admission")
                return current()

            try:
                admit_processor(db, entry, check)
            finally:
                if entry.binding.id == "slow1":
                    loop.call_soon_threadsafe(finished.set)
                if entry.binding.id == "bad1":
                    loop.call_soon_threadsafe(conflict.set)

        with (
            patch.object(link, "call", side_effect=receive),
            patch(
                "src.ear_core.processing.discovery.admit_processor", side_effect=apply
            ),
        ):
            job = asyncio.create_task(directory.run())
            try:
                async with asyncio.timeout(5):
                    link.refresh(
                        {
                            "service": "ear.processor",
                            "revision": 1,
                            "bindings": [provider("slow"), provider("good")],
                        }
                    )
                    await blocked.wait()
                    await directory.changed.wait()
                    self.assertEqual(set(directory.snapshot()), {"lab.good.main"})
                    with self.db.connect() as conn:
                        with self.assertRaises(LookupError):
                            read_format(conn, "lab.pending.v1")
                        original = read_format(conn, READING)
                    link.refresh(
                        {
                            "service": "ear.processor",
                            "revision": 2,
                            "bindings": [provider("good"), provider("bad")],
                        }
                    )
                    release.set()
                    await finished.wait()
                    await conflict.wait()
                    self.assertEqual(set(directory.snapshot()), {"lab.good.main"})
                    with self.db.connect() as conn:
                        self.assertEqual(read_format(conn, READING), original)
                        for name in ("lab.pending.v1", "lab.a.v1"):
                            with self.assertRaises(LookupError):
                                read_format(conn, name)
            finally:
                release.set()
                link.stopping.set()
                await asyncio.wait_for(job, 5)
