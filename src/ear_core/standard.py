"""仅供独立 dev0-2 验收包调用。正式 dev0-1 装配不包含此入口。"""

import asyncio
from pathlib import Path

import uvicorn
from fastapi import APIRouter, Response

from src.tenon_rpc import Frame, connect

from .auth import build_auth_router
from .config import AuthConfig, load_config
from .database import Database, open_database
from .http.errors import EarAPI, problem_responses, register_error_handlers
from .http.limits import RequestLimits
from .processing.consents import consent_router
from .processing.live_api import task_router
from .processing.runtime import ProcessorRuntime
from .raw_data.api import router as raw_router
from .records.api import router as record_router
from .server import InfoResponse

VERSION = "0.9.0-dev.1"
API = "dev0-2"


def create_standard(
    db: Database, auth: AuthConfig, runtime: ProcessorRuntime
) -> EarAPI:
    service = EarAPI(
        title="Ear dev0-2 处理器联调", version=VERSION, responses=problem_responses()
    )
    service.state.database = db
    service.state.on_upload = runtime.on_upload
    prefix = f"/api/{API}"
    service.add_middleware(
        RequestLimits, upload_limit=db.max_upload_bytes, prefix=prefix
    )
    register_error_handlers(service)

    @service.get("/info")
    def info(response: Response) -> InfoResponse:
        response.headers["Cache-Control"] = "no-store"
        return InfoResponse(
            instance_id=db.instance_id,
            server_version=VERSION,
            api_versions=[API],
            mode="normal",
        )

    router = APIRouter(prefix=prefix)
    router.include_router(build_auth_router(auth))
    router.include_router(raw_router)
    router.include_router(record_router)
    router.include_router(consent_router(runtime.snapshot))
    router.include_router(task_router(runtime.lookup))
    service.include_router(router)
    return service


async def main() -> None:
    link = await connect()
    runtime: ProcessorRuntime
    http: asyncio.Task[None] | None = None
    server: uvicorn.Server

    async def start(settings: Frame) -> None:
        nonlocal runtime, server, http
        if set(settings) != {"config_path"}:
            raise ValueError("expected config_path only")
        path = Path(settings["config_path"])
        if not path.is_absolute():
            raise ValueError("absolute config required")
        config = load_config(path)
        if config.storage is None or config.server.host != "127.0.0.1":
            raise ValueError("only initialized loopback storage is supported")
        db = await asyncio.to_thread(
            open_database, config.storage, path.resolve().parent
        )
        runtime = ProcessorRuntime(db, link)
        await runtime.recover()
        server = uvicorn.Server(
            uvicorn.Config(
                create_standard(db, config.auth, runtime),
                host="127.0.0.1",
                port=config.server.port,
                access_log=False,
                proxy_headers=False,
                timeout_graceful_shutdown=3,
            )
        )
        http = asyncio.create_task(server.serve())
        async with asyncio.timeout(12):
            while not server.started:
                if http.done() or link.stopping.is_set():
                    raise RuntimeError("test server stopped")
                await asyncio.sleep(0.01)

    async def invoke(key: int, params: Frame) -> Frame:
        return await runtime.invoke(key, params)

    async def work() -> None:
        assert http is not None
        job = asyncio.create_task(runtime.run())
        try:
            done, _ = await asyncio.wait(
                [job, http], return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    async def close() -> None:
        if http is not None:
            server.should_exit = True
            await http

    await link.run("ear.core.main", VERSION, start, invoke, work, close)


if __name__ == "__main__":
    asyncio.run(main())
