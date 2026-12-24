"""独立对话处理器。只依赖 Tenon SDK 与本包的解析函数。"""

import asyncio
import hashlib
import json
import re
from pathlib import Path

from tenon_sdk import Frame, RpcError, ServiceError, Session

if __package__:
    from .conversation_processor import MAX_INPUT, extract
else:  # Tenon 独立交付包使用扁平布局。
    from conversation_processor import MAX_INPUT, extract


async def read_window(window: Frame, remaining: int) -> bytes:
    size = window["size"]
    if (
        type(size) is not int
        or not 0 < size <= remaining
        or not re.fullmatch("[0-9a-f]{64}", window["key"])
    ):
        raise ValueError("invalid window")
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_unix_connection("\0" + window["endpoint"])
        try:
            writer.write(bytes.fromhex(window["key"]))
            await writer.drain()
            data = await reader.readexactly(size)
            if await reader.read(1):
                raise ValueError("window overflow")
            return data
        finally:
            writer.close()
            await writer.wait_closed()


async def main() -> None:
    peer = await Session.stdio()
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    lock = asyncio.Lock()
    job: asyncio.Task[None] | None = None

    def binding() -> str | None:
        return peer.select("ear.task_context", "ear.core.main", "1.0")

    async def initialize(config: Frame) -> None:
        if config or not binding():
            raise ValueError("expected Core and no module configuration")

    async def process(target: str, ctx: Frame) -> None:
        auth = {"handle": ctx["handle"]}

        async def call(method: str, **fields: object) -> Frame:
            if binding() != target:
                raise ServiceError("interrupted")
            reply = await peer.call(target, method, auth | fields)
            if binding() != target or (
                method in ("check", "heartbeat") and reply != {}
            ):
                raise ServiceError("interrupted")
            return reply

        async def compute() -> Frame | str:
            total = ctx["file_size_bytes"]
            if (
                ctx["type"] != "agent_conversation"
                or ctx["format"] != "demo.conversation.v1"
                or type(total) is not int
                or total < 0
            ):
                return "invalid-input"
            if total > MAX_INPUT:
                return "input-too-large"
            await call("heartbeat")
            data = bytearray()
            while len(data) < total:
                window = await call("next", offset=len(data))
                data.extend(await read_window(window, total - len(data)))
            if binding() != target:
                raise ServiceError("interrupted")
            try:
                rows = await asyncio.to_thread(extract, bytes(data))
            except ValueError:
                return "invalid-input"
            return {
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "records": rows,
            }

        try:
            try:
                result = await compute()
            except OSError, EOFError, RpcError:
                result = "interrupted"
            except KeyError, TypeError, ValueError, RuntimeError:
                result = "processor-failed"
            # 解析在工作线程中进行。返回时必须复查原句柄，不跟随新绑定或重试提交。
            await call("check")
            if isinstance(result, str):
                await call("fail", reason=result)
            else:
                await call("complete", **result)
        except RpcError, ServiceError, OSError:
            return

    async def cancel_job() -> None:
        nonlocal job
        if job:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            job = None

    async def start(key: int, params: Frame) -> Frame:
        nonlocal job
        args = params["arguments"]
        if (
            params["service"] != "demo.processor"
            or params["version"] != "2.0"
            or params["method"] != "start"
            or params["caller"]["module"] != "ear.core.main"
            or not isinstance(params["caller"]["instance"], str)
            or not params["caller"]["instance"]
            or set(args) != {"ticket"}
            or not isinstance(args["ticket"], str)
            or not args["ticket"]
        ):
            raise ServiceError("invalid-input")
        async with lock:
            target = binding()
            if not target:
                raise ServiceError("interrupted")
            ctx = await peer.call(
                target, "accept", {"ticket": args["ticket"], "proof": proof}, parent=key
            )
            if binding() != target or not ctx["handle"]:
                raise ServiceError("interrupted")
            # 每安装只有一个串行槽；只有新票据被 Core 接受后才能替换旧工作。
            await cancel_job()
            job = asyncio.create_task(process(target, ctx))
            return {"accepted": True}

    await peer.run(
        "demo.conversation.main", "0.2.0", initialize, start, close=cancel_job
    )


if __name__ == "__main__":
    asyncio.run(main())
