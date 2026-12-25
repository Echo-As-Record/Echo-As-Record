"""只在 标准服务的临时运行根启动；不启动 HTTP 或任务执行器。"""

import asyncio
import json
from pathlib import Path

from src.ear_core.processing.discovery import ProcessorDirectory
from src.tenon_rpc import Frame, Rejected, connect


async def main() -> None:
    link = await connect()

    async def start(config: Frame) -> None:
        if config:
            raise ValueError("unexpected config")

    async def refuse(_key: int, _frame: Frame) -> Frame:
        raise Rejected("permission-denied")

    async def work() -> None:
        log = Path(link.resources["data"]) / "observations"
        directory = ProcessorDirectory(link)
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

    await link.run("ear.core.main", "0.0.1", start, refuse, work)


if __name__ == "__main__":
    asyncio.run(main())
