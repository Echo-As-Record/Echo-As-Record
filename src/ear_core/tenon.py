"""以普通 Tenon 模块运行 Ear HTTP 和持久任务消费，不给处理器数据库或文件路径。"""

import asyncio
from pathlib import Path

import uvicorn

from src.tenon_rpc import Frame, Link, Rejected, connect

from .common import SERVER_VERSION
from .config import load_config
from .database import Database, open_database
from .gateway.calls import Gateway
from .processing.context import TaskLane
from .processing.registry import TASK_SERVICE, Registration, executable_registrations
from .processing.worker import claim_next, recover_expired
from .server import create_app


class Core:
    def __init__(self, link: Link) -> None:
        self.link = link
        self.lanes: dict[str, TaskLane] = {}
        self.capacity = asyncio.Semaphore(8)
        self.db: Database
        self.server: uvicorn.Server
        self.http: asyncio.Task[None] | None = None

    async def start(self, settings: Frame) -> None:
        if set(settings) != {"config_path"}:
            raise ValueError("expected config_path only")
        path = Path(settings["config_path"])
        if not path.is_absolute():
            raise ValueError("expected absolute path")
        config = load_config(path)
        if config.storage is None or config.server.host != "127.0.0.1":
            raise ValueError("only loopback with initialized storage is supported")
        self.db = await asyncio.to_thread(
            open_database, config.storage, path.resolve().parent
        )
        self.gateway = Gateway(self.db, self.link)
        self.registrations = await asyncio.to_thread(executable_registrations, self.db)
        self.lanes = {
            entry.processor.id: TaskLane(self.db, self.link, entry.processor)
            for entry in self.registrations
        }
        self.server = uvicorn.Server(
            uvicorn.Config(
                create_app(self.db, config.auth, self.gateway),
                host=config.server.host,
                port=config.server.port,
                access_log=False,
                proxy_headers=False,
                log_config=None,
                timeout_graceful_shutdown=3,
            )
        )
        self.http = asyncio.create_task(self.server.serve())
        async with asyncio.timeout(15):
            while not self.server.started:
                if self.http.done() or self.link.stopping.is_set():
                    raise ConnectionError("HTTP startup failed")
                await asyncio.sleep(0.01)

    async def read(self, _i: int, params: Frame) -> Frame:
        if params.get("service") == "ear.context":
            return await self.gateway.resolve(params)
        if params.get("service") == TASK_SERVICE:
            # 路由来自 Tenon 的真实 caller，不接受业务参数指定目标或账号。
            lane = self.lanes.get(params["caller"]["module"])
            if lane is None:
                raise Rejected("source-unavailable")
            return await lane.invoke(params)
        raise Rejected("source-unavailable")

    async def _task_lane(self, entry: Registration) -> None:
        processor = entry.processor
        lane = self.lanes[processor.id]
        target = (processor.service, processor.id, processor.spec.version)
        while not self.link.stopping.is_set():
            if self.link.select(*target) is not None:
                # 拿到并发名额以后才开始领取和计时；等待期间绑定可能已经更换。
                async with self.capacity:
                    binding = self.link.select(*target)
                    if binding is not None:
                        claim = await asyncio.to_thread(
                            claim_next, self.db, processor.id, expected=entry
                        )
                        if claim is not None:
                            await lane.dispatch(claim, binding)
                            continue
            await asyncio.sleep(0.5)

    async def _recover(self) -> None:
        while not self.link.stopping.is_set():
            await asyncio.to_thread(recover_expired, self.db)
            await asyncio.sleep(5)

    async def work(self) -> None:
        assert self.http is not None
        tasks = [
            asyncio.create_task(self._task_lane(entry)) for entry in self.registrations
        ]
        tasks.append(asyncio.create_task(self._recover()))
        try:
            done, _ = await asyncio.wait(
                [*tasks, self.http], return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        if self.http is not None:
            self.server.should_exit = True
            await self.http


async def main() -> None:
    link = await connect()
    core = Core(link)
    await link.run(
        "ear.core.main", SERVER_VERSION, core.start, core.read, core.work, core.close
    )


if __name__ == "__main__":
    asyncio.run(main())
