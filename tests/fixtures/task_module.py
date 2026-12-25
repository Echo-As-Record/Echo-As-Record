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
    standard = "ear.processor" in manifest["modules"][0]["provides"]
    version = (
        "2.0"
        if standard
        else manifest["modules"][0]["extensions"]["ear"]["processor"]["task_protocol"]
    )
    proof = (
        None
        if standard
        else json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    )
    job: asyncio.Task[None] | None = None
    previous: str | None = None

    def binding() -> str:
        current = peer.select("ear.task_context", "ear.core.main", version)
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
        if data == b"reject":
            if standard:
                await peer.call(
                    target,
                    "reject",
                    auth | {"reason": "invalid-input", "message": "无法识别测试数据。"},
                )
            else:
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
        if data.startswith(b"stage-") or data == b"hold":
            folder = Path(peer.resources["data"])

            async def append(index: int, records: list[Frame]) -> Frame:
                part = auth | {"index": index, "records": records}
                reply = await peer.call(target, "stage", part)
                assert set(reply) == {"index", "count", "receipt"}
                assert reply["index"] == index and reply["count"] == len(records)
                return reply

            async def wait_at(marker: str) -> bool:
                (folder / marker).touch()
                while not (folder / (marker + "-go")).exists():
                    try:
                        await peer.call(target, "check", auth)
                    except RpcError:
                        return False
                    await asyncio.sleep(0.05)
                return True

            if data == b"stage-large":
                # 每帧在开发限额内，合计超过一个 Tenon 帧、100 条和单次提交上限。
                block: Frame = {}
                for index in range(6):
                    group = [
                        row | {"content": f"{index}:{i}:" + "x" * 9000}
                        for i in range(40)
                    ]
                    block = await append(index, group)
                    if index == 0:
                        assert await append(0, group) == block
                        if not await wait_at("staged"):
                            return
                sealed = auth | {
                    "size": len(data),
                    "sha256": digest,
                    "chunks": 6,
                    "count": 240,
                    "receipt": block["receipt"],
                }
                assert await peer.call(target, "complete", sealed) == {"received": True}
                return
            first = await append(0, [row])
            if standard and data == b"stage-reject":
                await peer.call(
                    target,
                    "reject",
                    auth
                    | {"reason": "unsupported-layout", "message": "不支持这种格式。"},
                )
                return
            if data == b"hold":
                await wait_at("held")
                return
            if data == b"stage-stop":
                if not (folder / "paused").exists():
                    await wait_at("paused")
                    return
                assert await peer.call(
                    target,
                    "complete",
                    auth
                    | {
                        "size": len(data),
                        "sha256": digest,
                        "chunks": 1,
                        "count": 1,
                        "receipt": first["receipt"],
                    },
                ) == {"received": True}
                return
            if data == b"stage-fail":
                await peer.call(target, "fail", auth | {"reason": "processor-failed"})
                return
            try:
                if data == b"stage-invalid":
                    await append(1, [row, row | {"evidence": "inferred"}])
                elif data == b"stage-conflict":
                    await append(0, [row | {"content": "changed"}])
                elif data == b"stage-gap":
                    await append(2, [row])
                elif data == b"stage-mixed":
                    await peer.call(
                        target,
                        "complete",
                        auth | {"size": len(data), "sha256": digest, "records": [row]},
                    )
                else:
                    await peer.call(
                        target,
                        "complete",
                        auth
                        | {
                            "size": len(data),
                            "sha256": digest,
                            "chunks": 2,
                            "count": 2,
                            "receipt": first["receipt"],
                        },
                    )
            except RpcError:
                return
            raise AssertionError("accepted a corrupt staged result")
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
        if standard and params["method"] == "describe":
            assert (
                params["caller"]["module"] == "ear.core.main"
                and params["version"] == "1.0"
                and params["arguments"] == {}
            )
            return {
                "inputs": [
                    {"type": "imu", "unformatted": True, "media_types": ["text/csv"]}
                ],
                "outputs": [{"type": "digest", "evidence": "computed"}],
                "formats": [],
            }
        if (
            params["caller"]["module"] != "ear.core.main"
            or params["service"] != ("ear.processor" if standard else "lab.analyze")
            or params["method"] != "start"
        ):
            raise ServiceError("invalid-input")
        assert set(params["arguments"]) == {"ticket"}
        target = binding()
        args = {"ticket": params["arguments"]["ticket"]}
        if proof is not None:
            args["proof"] = proof
        else:
            for wrong in [args | {"proof": "0" * 64}, {"ticket": "foreign"}]:
                try:
                    await peer.call(target, "accept", wrong, parent=key)
                except RpcError:
                    pass
                else:
                    raise AssertionError("accepted extra fields or wrong ticket")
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
