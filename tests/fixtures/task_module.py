"""独立测试模块：只依赖标准库及 Tenon SDK，不导入 Eupho。"""

import asyncio
import hashlib
import tomllib
from pathlib import Path

from tenon_sdk import Frame, RpcError, ServiceError, Session


async def main() -> None:
    peer = await Session.stdio()
    manifest = tomllib.loads(Path("package.toml").read_text())
    module = f"lab.{manifest['package']['id']}.main"
    job: asyncio.Task[None] | None = None
    previous: str | None = None

    def binding() -> str:
        minimum = manifest["modules"][0]["requires"][0]["version"]
        current = peer.select("eupho.task_context", "eupho.core.main", minimum)
        if not current:
            raise ServiceError("interrupted")
        return current

    async def start(config: Frame) -> None:
        assert not config and binding()

    async def process(target: str, ctx: Frame, uppercase: bool) -> None:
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
        # 只保存故障注入标记的短前缀，实际原件分块计算摘要。
        size = ctx["file_size_bytes"]
        digest = hashlib.sha256()
        data = b""
        if size:
            with await peer.create_pipe(target, "receive") as pipe:
                request = auth | {"pipe_id": pipe.pipe_id}
                invalid = [request | {"raw_data_id": "other"}, auth]
                if previous:
                    invalid.append(request | {"handle": previous})
                for bad in invalid:
                    try:
                        await peer.call(target, "open", bad)
                    except RpcError:
                        pass
                    else:
                        raise AssertionError("accepted an invalid open")
                previous = ctx["handle"]
                assert await peer.call(target, "open", request) == {"size": size}
                async with asyncio.timeout(10):
                    remaining = size
                    while remaining:
                        piece = await pipe.read(min(remaining, 32767))
                        assert piece
                        digest.update(piece)
                        if size <= 128:
                            data += piece
                        remaining -= len(piece)
                    assert not await pipe.read(1)
        if data == b"reject":
            await peer.call(
                target,
                "reject",
                auth | {"reason": "invalid-input", "message": "无法识别测试数据。"},
            )
            return
        checksum = digest.hexdigest()
        row: Frame = {
            "type": "digest",
            "started_at": ctx["started_at"],
            "ended_at": None,
            "evidence": "computed",
            "content": f"{module}:{checksum.upper() if uppercase else checksum}",
        }

        async def emit(record: Frame) -> None:
            assert await peer.call(target, "emit", auth | {"record": record}) == {
                "received": True
            }

        receipt = auth | {"size": size, "sha256": checksum}
        folder = Path(peer.resources["data"])

        async def wait_at(marker: str) -> None:
            (folder / marker).touch()
            while not (folder / (marker + "-go")).exists():
                await asyncio.sleep(0.05)

        try:
            if data in (b"partial", b"partial-empty", b"stage-bad-coverage"):
                if data != b"partial-empty":
                    await emit(row)
                receipt["coverage"] = {
                    "succeeded_units": 0 if data == b"stage-bad-coverage" else 2,
                    "failed_units": 1,
                    "gaps": [
                        {"start_ms": 300, "end_ms": 600, "reason": "window-timeout"}
                    ],
                    "gaps_truncated": False,
                }
            elif data == b"stage-large":
                for n in range(240):
                    await emit(row | {"content": f"{n // 40}:{n % 40}:" + "x" * 9000})
                    if n == 39:
                        await wait_at("staged")
            else:
                await emit(row)
                if data == b"stage-reject":
                    await peer.call(
                        target,
                        "reject",
                        auth
                        | {
                            "reason": "unsupported-layout",
                            "message": "不支持这种格式。",
                        },
                    )
                    return
                if data == b"stage-disconnect":
                    await wait_at("detached")
                    return
                if data == b"hold":
                    await wait_at("held")
                if data == b"stage-stop" and not (folder / "paused").exists():
                    await wait_at("paused")
                    return
                if data == b"stage-fail":
                    await peer.call(
                        target, "fail", auth | {"reason": "processor-failed"}
                    )
                    return
                if data in (b"stage-invalid", b"mismatch"):
                    await emit(row | {"evidence": "inferred"})
                if data == b"forged":
                    await emit(row | {"raw_data_id": "other"})
                if data == b"stage-gap":
                    await peer.call(target, "emit", auth | {"index": 3, "record": row})
                if data == b"stage-conflict":
                    await peer.call(target, "emit", auth | {"records": [row]})
                if data == b"stage-mixed":
                    receipt["records"] = [row]
                if data == b"stage-incomplete":
                    receipt.pop("sha256")
                if data == b"bad-size":
                    receipt["size"] = size + 1
                if data == b"bad-digest":
                    receipt["sha256"] = "0" * 64
            assert await peer.call(target, "complete", receipt) == {"received": True}
        except RpcError:
            if not (
                data.startswith(b"stage-")
                or data in (b"bad-size", b"bad-digest", b"forged", b"mismatch")
            ):
                raise

    async def invoke(key: int, params: Frame) -> Frame:
        nonlocal job
        if (
            params["caller"]["module"] != "eupho.core.main"
            or not params["caller"]["instance"]
            or params["service"] != "eupho.processor"
            or params["version"] != "2.0"
        ):
            raise ServiceError("invalid-input")
        custom = module == "lab.digest.main"
        if params["method"] == "describe" and params["arguments"] == {}:
            desc: Frame = {
                "inputs": [
                    {"type": "imu", "unformatted": True, "media_types": ["text/csv"]}
                ],
                "outputs": [{"type": "digest", "evidence": "computed"}],
                "formats": [],
            }
            if custom:
                desc["settings"] = {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "uppercase": {
                            "type": "boolean",
                            "title": "大写摘要",
                            "default": False,
                        }
                    },
                }
            return desc
        args = params["arguments"]
        expected = {"handle", "input", "settings"} if custom else {"handle", "input"}
        if params["method"] != "start" or set(args) != expected:
            raise ServiceError("invalid-input")
        if custom:
            assert (
                set(args["settings"]) == {"uppercase"}
                and type(args["settings"]["uppercase"]) is bool
            )
        target = binding()
        if job:
            if not job.done():
                job.cancel()
            await asyncio.gather(job, return_exceptions=True)
        job = asyncio.create_task(
            process(
                target,
                {"handle": args["handle"], **args["input"]},
                custom and args["settings"]["uppercase"],
            )
        )
        return {"accepted": True}

    async def close() -> None:
        if job:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    await peer.run(module, "1.0.0", start, invoke, close=close)


if __name__ == "__main__":
    asyncio.run(main())
