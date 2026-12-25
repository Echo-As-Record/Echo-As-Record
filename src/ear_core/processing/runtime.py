"""只从获准的实时目录调度；不扫描旧安装或历史原件。"""

import asyncio
from collections.abc import Callable

from psycopg import Connection
from psycopg.rows import DictRow

from src.tenon_rpc import Frame, Link, Rejected

from ..database import Database
from ..raw_data.models import RawData
from .capabilities import DescribedProcessor
from .context import blocking
from .discovery import ProcessorDirectory
from .live_context import LiveLane
from .live_tasks import LiveRun, recover_interrupted, schedule
from .registry import TASK_SERVICE


class ProcessorRuntime:
    def __init__(self, db: Database, link: Link):
        self.db = db
        self.link = link
        self.directory = ProcessorDirectory(link, db)
        self.lanes: dict[str, LiveLane] = {}
        self.capacity = asyncio.Semaphore(8)

    def snapshot(self) -> dict[str, DescribedProcessor]:
        return {
            name: entry
            for name, entry in self.directory.snapshot().items()
            if (lane := self.lanes.get(name)) is not None and lane.current()
        }

    def lookup(self, name: str) -> tuple[DescribedProcessor, LiveRun] | None:
        lane = self.lanes.get(name)
        if lane is None or not lane.current():
            return None
        return lane.entry, lane.run

    def on_upload(self) -> Callable[[Connection[DictRow], RawData], None]:
        # 本轮候选由事件循环固定，事务内在线程调用，等待期间只允许失效。
        runs = [lane.run for lane in self.lanes.values() if lane.current()]

        def enqueue(conn: Connection[DictRow], raw: RawData) -> None:
            schedule(runs)(conn, raw)

        return enqueue

    async def invoke(self, _key: int, params: Frame) -> Frame:
        if params["service"] != TASK_SERVICE or params["version"] != "2.0":
            raise Rejected("source-unavailable")
        lane = self.lanes.get(params["caller"]["module"])
        if lane is None or not lane.current() or lane.active is None:
            raise Rejected("source-unavailable")
        return await lane.active.invoke(params)

    def _new(self, entry: DescribedProcessor) -> LiveLane:
        name = entry.binding.provider

        def current() -> bool:
            return self.lanes.get(name) is lane and self.directory.current(entry)

        lane = LiveLane(self.db, self.link, entry, current)
        return lane

    async def _worker(self, lane: LiveLane) -> None:
        while lane.current():
            async with self.capacity:
                if not lane.current():
                    return
                claim = await blocking(lambda: lane.run.claim(self.db))
                if claim is not None:
                    await lane.dispatch(claim)
                    continue
            await asyncio.sleep(0.25)

    async def run(self) -> None:
        # 调用者在打开 HTTP 入口前已完成独占恢复。
        jobs: dict[str, asyncio.Task[None]] = {}
        async with asyncio.TaskGroup() as group:
            watch = group.create_task(self.directory.run())
            try:
                while not self.link.stopping.is_set():
                    self.directory.changed.clear()
                    for name, lane in list(self.lanes.items()):
                        if not lane.current():
                            del self.lanes[name]
                            jobs.pop(name).cancel()
                            group.create_task(
                                blocking(lambda old=lane: old.run.retire(self.db))
                            )
                    for name, entry in self.directory.snapshot().items():
                        if name not in self.lanes:
                            lane = self._new(entry)
                            self.lanes[name] = lane
                            jobs[name] = group.create_task(self._worker(lane))
                    await self.directory.changed.wait()
            finally:
                watch.cancel()
                remaining = list(self.lanes.values())
                self.lanes.clear()
                for task in jobs.values():
                    task.cancel()
                await asyncio.gather(
                    *(
                        blocking(lambda old=lane: old.run.retire(self.db))
                        for lane in remaining
                    )
                )

    async def recover(self) -> None:
        await blocking(lambda: recover_interrupted(self.db))
