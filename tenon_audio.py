"""G1 音频原件一致性探针。只核对字节，不解码、不转写、不持久化原件。"""

import asyncio
import hashlib
import json
import re
from pathlib import Path

from tenon_rpc import Frame, Link, Rejected, connect


async def read_window(window: Frame, expected: int) -> bytes:
    address = window["endpoint"]
    if (
        not re.fullmatch("ear-g1-[0-9a-f]{32}", address)
        or not re.fullmatch("[0-9a-f]{64}", window["key"])
        or type(window["size"]) is not int
        or window["size"] != expected
        or not 0 < expected <= 1024 * 1024
    ):
        raise ValueError("invalid window")
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_unix_connection("\0" + address)
        try:
            writer.write(bytes.fromhex(window["key"]))
            await writer.drain()
            data = await reader.readexactly(expected)
            if await reader.read(1):
                raise ValueError("window overflow")
            return data
        finally:
            writer.close()
            await writer.wait_closed()


class Probe:
    def __init__(self, link: Link, proof: str):
        self.link = link
        self.proof = proof
        self.job: asyncio.Task[None] | None = None
        self.lock = asyncio.Lock()

    async def start(self, i: int, params: Frame) -> Frame:
        binding = self.link.binding
        if (
            not binding
            or params["service"] != "demo.audio_probe"
            or params["version"] != "1.0"
            or params["caller"]["module"] != "ear.core.main"
            or not params["caller"]["instance"]
            or params["method"] != "start"
            or set(params["arguments"]) != {"ticket"}
        ):
            raise Rejected()
        async with self.lock:
            # 只在 Core 已接受当前握手后，才允许新的尝试取代失效任务。
            ctx = await self.link.call(
                binding,
                "accept",
                {"ticket": params["arguments"]["ticket"], "proof": self.proof},
                parent=i,
            )
            await self.close()
            self.job = asyncio.create_task(self.run(binding, ctx))
            return {"accepted": True}

    async def run(self, binding: str, ctx: Frame) -> None:
        auth = {"handle": ctx["handle"]}

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(20)
                await self.link.call(binding, "heartbeat", auth)

        async def consume() -> None:
            total = ctx["file_size_bytes"]
            digest = hashlib.sha256()
            offset = 0
            while offset < total:
                window = await self.link.call(
                    binding, "next", auth | {"offset": offset}
                )
                data = await read_window(window, min(total - offset, 1024 * 1024))
                digest.update(data)
                offset += len(data)
            row = {
                "type": "audio_integrity",
                "evidence": "computed",
                "started_at": ctx["started_at"],
                "ended_at": ctx["ended_at"],
                "content": f"已核对原件长度与摘要（{offset} 字节）。",
            }
            await self.link.call(
                binding,
                "complete",
                auth | {"size": offset, "sha256": digest.hexdigest(), "records": [row]},
            )

        tasks = (asyncio.create_task(heartbeat()), asyncio.create_task(consume()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except OSError, EOFError, Rejected, ValueError, KeyError, TypeError:
            try:
                await self.link.call(binding, "fail", auth)
            except Rejected, OSError:
                pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
            self.job = None


async def main() -> None:
    link = await connect("ear.streams", "ear.core.main")
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    probe = Probe(link, proof)

    async def initialize(settings: Frame) -> None:
        if settings or not link.binding:
            raise ValueError("expected Core")

    await link.run(
        "demo.audio.main",
        "0.1.0",
        initialize,
        probe.start,
        link.stopping.wait,
        probe.close,
    )


if __name__ == "__main__":
    asyncio.run(main())
