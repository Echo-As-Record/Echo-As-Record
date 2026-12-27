"""以普通 Tenon 模块运行 Eupho HTTP 和获准的业务服务，不给处理器数据库或文件路径。"""

import asyncio
import sys
from contextlib import ExitStack

import uvicorn

from src.tenon_rpc import Frame, Link, connect

from .cluster import Cluster
from .common import SERVER_VERSION
from .database import Database
from .gateway.calls import Gateway
from .modules.catalog import AppDirectory
from .processing.context import blocking
from .processing.runtime import ProcessorRuntime
from .server import create_app


class Core:
    def __init__(self, link: Link) -> None:
        self.link = link
        self.owner = ExitStack()
        self.runtime: ProcessorRuntime
        self.db: Database
        self.server: uvicorn.Server
        self.http: asyncio.Task[None] | None = None

    async def start(self, settings: Frame) -> None:
        self.cluster = Cluster(self.link.resources)
        config, database = await blocking(
            lambda: self.owner.enter_context(self.cluster.open(settings))
        )
        self.db = await blocking(lambda: self.owner.enter_context(database.writer()))
        self.gateway = Gateway(self.db, self.link, AppDirectory(self.db, self.link))
        self.runtime = ProcessorRuntime(self.db, self.link)
        self.server = uvicorn.Server(
            uvicorn.Config(
                create_app(
                    self.db,
                    gateway=self.gateway,
                    runtime=self.runtime,
                    legacy_data_api=config.server.legacy_data_api,
                ),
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
        self.cluster.check()

    async def read(self, _i: int, params: Frame) -> Frame:
        if params.get("service") == "eupho.context":
            return await self.gateway.callback(params)
        return await self.runtime.invoke(_i, params)

    async def _watch_owner(self) -> None:
        def check() -> None:
            with self.db.connect():
                pass

        while not self.link.stopping.is_set():
            for _ in range(10):
                await asyncio.sleep(0.5)
                self.cluster.check()
            await blocking(check)

    async def work(self) -> None:
        assert self.http is not None
        tasks = [
            asyncio.create_task(self.runtime.run()),
            asyncio.create_task(self._watch_owner()),
            asyncio.create_task(self.gateway.directory.run()),
        ]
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
        try:
            if self.http is not None:
                self.server.should_exit = True
                await self.http
        finally:
            await blocking(self.owner.close)


async def main() -> None:
    link = await connect()
    core = Core(link)
    with core.owner:
        await link.run(
            "eupho.core.main",
            SERVER_VERSION,
            core.start,
            core.read,
            core.work,
            core.close,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:  # noqa: BLE001 - 进程边界只输出异常类别
        # 初始化帧含一次性管理员密码。不要渲染 SDK、数据库或验证异常正文。
        print(f"Eupho Core 停止：{type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
