"""只在 E1 的临时运行根启动；不启动 HTTP 或任务执行器。"""

import asyncio
import json
from pathlib import Path

from src.ear_core.processing.capabilities import describe, processor_bindings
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
        known: dict[str, Frame] = {}
        while not link.stopping.is_set():
            link.changed.clear()
            candidates = processor_bindings(link)
            active: dict[str, Frame] = {}
            for provider, binding in candidates.items():
                if binding.id in known:
                    active[binding.id] = known[binding.id]
                    continue
                try:
                    result = await describe(link, binding)
                except Rejected, ValueError:
                    continue
                active[binding.id] = {
                    "module": provider,
                    "version": result.binding.provider_version,
                    "service_version": result.binding.version,
                    "name": result.binding.provider_name,
                    "description": result.description.model_dump(exclude_none=True),
                }
            if link.changed.is_set():
                continue
            known = active
            with log.open("a", encoding="utf-8") as output:
                print(json.dumps(active), file=output)
            await link.changed.wait()

    await link.run("ear.core.main", "0.0.1", start, refuse, work)


if __name__ == "__main__":
    asyncio.run(main())
