"""独立测试模块：只依赖标准库及 Tenon SDK，不导入 Ear。"""

import asyncio
import hashlib
import json
import tomllib
from pathlib import Path

from tenon_sdk import Frame, RpcError, ServiceError, Session


async def main() -> None:
    peer = await Session.stdio()
    manifest = tomllib.loads(Path("package.toml").read_text())
    module = f"lab.{manifest['package']['id']}.main"
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    job: asyncio.Task[None] | None = None
    previous: str | None = None

    def binding() -> str:
        current = peer.select("ear.task_context", "ear.core.main", "1.0")
        if not current:
            raise ServiceError("interrupted")
        return current

    async def start(config: Frame) -> None:
        assert not config and binding()

    async def process(target: str, ctx: Frame) -> None:
        nonlocal previous
        auth = {"handle": ctx["handle"]}
        assert set(ctx) == {
            "handle",
            "file_size_bytes",
            "type",
            "format",
            "media_type",
            "started_at",
            "ended_at",
            "timezone",
        }
        assert ctx["type"] == "imu"
        if previous:
            try:
                await peer.call(target, "check", {"handle": previous})
            except RpcError:
                pass
            else:
                raise AssertionError("accepted stale context")
        previous = ctx["handle"]
        assert await peer.call(target, "heartbeat", auth) == {}
        try:
            await peer.call(
                target, "next", auth | {"offset": 0, "raw_data_id": "other"}
            )
        except RpcError:
            pass
        else:
            raise AssertionError("accepted a source selector")
        pieces = bytearray()
        while len(pieces) < ctx["file_size_bytes"]:
            chunk = await peer.call(target, "next", auth | {"offset": len(pieces)})
            assert set(chunk) == {"endpoint", "size", "key"}
            assert 0 < chunk["size"] <= 1024 * 1024
            async with asyncio.timeout(5):
                reader, writer = await asyncio.open_unix_connection(
                    "\0" + chunk["endpoint"]
                )
                try:
                    writer.write(bytes.fromhex(chunk["key"]))
                    await writer.drain()
                    pieces.extend(await reader.readexactly(chunk["size"]))
                    assert not await reader.read(1)
                finally:
                    writer.close()
                    await writer.wait_closed()
        data = bytes(pieces)
        if data == b"hold":
            # 主程序按文件标记决定何时撤权，不用时长猜测。
            (Path(peer.resources["data"]) / "held").touch()
            while True:
                try:
                    await peer.call(target, "check", auth)
                except RpcError:
                    return
                await asyncio.sleep(0.05)
        if data == b"reject":
            await peer.call(target, "fail", auth | {"reason": "invalid-input"})
            return
        digest = hashlib.sha256(data).hexdigest()
        row: Frame = {
            "type": "digest",
            "started_at": ctx["started_at"],
            "ended_at": None,
            "evidence": "computed",
            "content": f"{module}:{digest}",
        }
        records = [row]
        if data == b"forged":
            records.append(row | {"raw_data_id": "other"})
        if data == b"mismatch":
            records.append(row | {"evidence": "inferred"})
        try:
            receipt = await peer.call(
                target,
                "complete",
                auth
                | {
                    "size": len(data) + int(data == b"bad-size"),
                    "sha256": "0" * 64 if data == b"bad-digest" else digest,
                    "records": records,
                },
            )
        except RpcError:
            if data not in (b"bad-size", b"bad-digest"):
                raise
        else:
            assert receipt == {"received": True}

    async def invoke(key: int, params: Frame) -> Frame:
        nonlocal job
        if (
            params["caller"]["module"] != "ear.core.main"
            or params["service"] != "lab.analyze"
            or params["method"] != "start"
        ):
            raise ServiceError("invalid-input")
        assert set(params["arguments"]) == {"ticket"}
        target = binding()
        args = {"ticket": params["arguments"]["ticket"], "proof": proof}
        ctx = await peer.call(target, "accept", args, parent=key)
        try:
            await peer.call(target, "accept", args, parent=key)
        except RpcError:
            pass
        else:
            raise AssertionError("accepted a ticket twice")
        if job:
            await asyncio.wait_for(job, 3)
        job = asyncio.create_task(process(target, ctx))
        return {"accepted": True}

    async def close() -> None:
        if job:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    await peer.run(module, "1.0.0", start, invoke, close=close)


if __name__ == "__main__":
    asyncio.run(main())
