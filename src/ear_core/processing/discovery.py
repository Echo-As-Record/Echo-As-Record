"""当前连接的处理器描述缓存。不表示账号已授权，也不保存安装或任务。"""

import asyncio
import logging
from dataclasses import dataclass

from psycopg import Error as DatabaseError
from tenon_sdk import Binding

from src.tenon_rpc import Link, Rejected

from ..database import Database
from ..http.errors import ApiError
from .capabilities import DescribedProcessor, describe, processor_bindings
from .consents import admit_processor, check_on_loop

_LOG = logging.getLogger(__name__)


@dataclass
class _Probe:
    binding: Binding
    result: DescribedProcessor | None = None
    attempted: bool = False
    admitting: bool = False


class ProcessorDirectory:
    """一个 Tenon 连接只运行一个目录，由它消费 SDK 的 changed 事件。"""

    def __init__(self, link: Link, db: Database) -> None:
        self._db = db
        self._link = link
        self._entries: dict[str, _Probe] = {}
        self.changed = asyncio.Event()
        self._started = False

    def snapshot(self) -> dict[str, DescribedProcessor]:
        # 先检查最新角色视图，即使通知已到而协调协程还没被调度也不能返回旧绑定。
        visible = processor_bindings(self._link)
        return {
            name: DescribedProcessor(
                probe.binding,
                probe.result.description.model_copy(deep=True),
                probe.result.generation,
            )
            for name, probe in self._entries.items()
            if probe.result is not None and probe.binding == visible.get(name)
        }

    def _invalidate(self) -> None:
        # 连续收到两个快照时，即使最终绑定相同也不能复活中间已失效的探测。
        visible = processor_bindings(self._link)
        for name, entry in list(self._entries.items()):
            if visible.get(name) != entry.binding:
                del self._entries[name]
                if entry.result is not None:
                    self.changed.set()

    def current(self, entry: DescribedProcessor) -> bool:
        probe = self._entries.get(entry.binding.provider)
        return (
            not self._link.stopping.is_set()
            and probe is not None
            and probe.result is not None
            and probe.result.generation == entry.generation
        )

    async def _probe(self, entry: _Probe) -> None:
        name = entry.binding.provider

        def current() -> bool:
            return (
                self._entries.get(name) is entry
                and processor_bindings(self._link).get(name) == entry.binding
            )

        try:
            result = await describe(self._link, entry.binding)
            if not current():
                return
            # 线程中的事务在返回前复核本轮探测。换绑时先摘除旧项，不能丢下仍在写库的线程。
            entry.admitting = True
            await asyncio.to_thread(
                admit_processor, self._db, result, check_on_loop(current)
            )
        except (
            Rejected,
            ValueError,
            TimeoutError,
            ConnectionError,
            RecursionError,
            ApiError,
            DatabaseError,
        ) as error:
            # 不打印异常正文、SQL 或远端回复。业务授权没有在这里生效。
            if current():
                _LOG.warning("处理器 %s 接入未通过 (%s)", name, type(error).__name__)
            # 同一绑定不在其他提供者反复上下线时重试。失败不替换任何有效描述。
            return
        if current():
            entry.result = result
            self.changed.set()

    async def run(self) -> None:
        if self._started:
            raise RuntimeError("discovery already started")
        self._started = True
        unsubscribe = self._link.subscribe(self._invalidate)
        jobs: dict[asyncio.Task[None], _Probe] = {}
        stopping = asyncio.create_task(self._link.stopping.wait())
        update = asyncio.create_task(self._link.changed.wait())
        try:
            while not self._link.stopping.is_set():
                self._link.changed.clear()
                current = processor_bindings(self._link)
                for name, binding in current.items():
                    if name not in self._entries:
                        self._entries[name] = _Probe(binding)
                for task, pending in list(jobs.items()):
                    if task.done():
                        del jobs[task]
                        if not task.cancelled():
                            task.result()
                    elif (
                        not pending.admitting
                        and self._entries.get(pending.binding.provider) is not pending
                    ):
                        task.cancel()
                # 只保留有限个在途调用；未探测的候选来自当前快照，不另建无界队列。
                for entry in self._entries.values():
                    if len(jobs) >= 8:
                        break
                    if not entry.attempted:
                        entry.attempted = True
                        jobs[asyncio.create_task(self._probe(entry))] = entry
                if update.done():
                    update = asyncio.create_task(self._link.changed.wait())
                await asyncio.wait(
                    [stopping, update, *jobs], return_when=asyncio.FIRST_COMPLETED
                )
        finally:
            unsubscribe()
            self._entries.clear()
            self.changed.set()
            update.cancel()
            stopping.cancel()
            for task, entry in jobs.items():
                if not entry.admitting:
                    task.cancel()
            await asyncio.gather(update, stopping, *jobs, return_exceptions=True)
