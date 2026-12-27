"""在临时运行根连接本地测试库，仅提供认证、处理器目录和授权路由。"""

import asyncio
import json
from pathlib import Path

import uvicorn

from src.eupho_core.auth import build_auth_router
from src.eupho_core.config import load_config
from src.eupho_core.database import open_database
from src.eupho_core.http.errors import EuphoAPI, register_error_handlers
from src.eupho_core.http.limits import RequestLimits
from src.eupho_core.processing.consents import consent_router
from src.eupho_core.processing.discovery import ProcessorDirectory
from src.tenon_rpc import Frame, Rejected, connect


async def main() -> None:
    link = await connect()

    directory: ProcessorDirectory
    http: asyncio.Task[None] | None = None
    server: uvicorn.Server

    async def start(config: Frame) -> None:
        nonlocal server, http, directory
        path = Path(config["config_path"])
        settings = load_config(path)
        if settings.storage is None or settings.server.host != "127.0.0.1":
            raise ValueError("expected local fixture")
        db = await asyncio.to_thread(open_database, settings.storage, path.parent)
        directory = ProcessorDirectory(link, db)
        app = EuphoAPI()
        app.state.database = db
        prefix = "/api/dev0-2"
        app.add_middleware(
            RequestLimits, upload_limit=db.max_upload_bytes, prefix=prefix
        )
        register_error_handlers(app)
        app.include_router(build_auth_router(settings.auth), prefix=prefix)
        app.include_router(consent_router(directory.snapshot), prefix=prefix)
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=settings.server.port,
                access_log=False,
                proxy_headers=False,
                timeout_graceful_shutdown=3,
            )
        )
        http = asyncio.create_task(server.serve())
        async with asyncio.timeout(10):
            while not server.started:
                if http.done() or link.stopping.is_set():
                    raise RuntimeError("test server stopped")
                await asyncio.sleep(0.01)

    async def close() -> None:
        if http is not None:
            server.should_exit = True
            await http

    async def refuse(_key: int, _frame: Frame) -> Frame:
        raise Rejected("permission-denied")

    async def work() -> None:
        log = Path(link.resources["data"]) / "observations"
        async with asyncio.TaskGroup() as group:
            group.create_task(directory.run())
            while not link.stopping.is_set():
                directory.changed.clear()
                active = {
                    item.binding.id: {
                        "module": provider,
                        "version": item.binding.provider_version,
                        "service_version": item.binding.version,
                        "name": item.binding.provider_name,
                        "description": item.description.model_dump(exclude_none=True),
                    }
                    for provider, item in directory.snapshot().items()
                }
                with log.open("a", encoding="utf-8") as output:
                    print(json.dumps(active), file=output)
                await directory.changed.wait()

    await link.run("eupho.core.main", "0.0.1", start, refuse, work, close)


if __name__ == "__main__":
    asyncio.run(main())
