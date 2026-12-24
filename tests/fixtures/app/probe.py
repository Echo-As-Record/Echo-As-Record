"""仅供临时宿主验收：按主体保存一个测试标记，跨两次调用探测临时资格。"""

import asyncio
import json
import os
import tomllib
from pathlib import Path

from tenon_sdk import Frame, RpcError, ServiceError, Session

# 与合成 IMU 样本配对的固定窗口，不在探针中实现日期或文档逻辑。
WINDOW = {"start": "2026-12-17T00:00:00Z", "end": "2026-12-18T00:00:00Z"}


async def main() -> None:
    peer = await Session.stdio()
    manifest = tomllib.loads(Path("package.toml").read_text())
    module = f"lab.{manifest['package']['id']}.main"
    (service,) = manifest["modules"][0]["provides"]
    proof = json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    pending: dict[str, Frame] = {}

    async def start(config: Frame) -> None:
        assert not config and peer.snapshot("ear.context") is not None

    async def invoke(i: int, params: Frame) -> Frame:
        binding = peer.select("ear.context", "ear.core.main", "1.0")
        context = params["arguments"]
        if (
            not binding
            or params["caller"]["module"] != "ear.core.main"
            or params["service"] != service
            or params["version"] != "1.0"
            or set(context) != {"user_context"}
        ):
            raise ServiceError("permission-denied")
        resolved = await peer.call(
            binding, "resolve", context | {"proof": proof}, parent=i
        )
        args, subject = resolved["input"], resolved["subject"]
        marker = Path(peer.resources["data"]) / subject
        method = params["method"]
        if method == "mark":
            marker.write_text(args["request_id"])
            return {"status": 200, "body": {"echo": args}}
        if method == "defer":
            task = {"task_id": args["request_id"]}
            grant = await peer.call(
                binding, "begin_task", context | task | WINDOW, parent=i
            )
            pending[subject] = task | {"user_context": grant["task_context"]}
            return {"status": 202, "body": task}
        command = args.get("command")
        if method == "scan" or command == "finish":
            auth = pending.pop(subject) if command == "finish" else context
            try:
                records = await peer.call(
                    binding, "read_records", auth | {"filter": WINDOW}, parent=i
                )
                if command == "finish":
                    assert await peer.call(binding, "end_task", auth, parent=i) == {
                        "accepted": True
                    }
            except RpcError as exc:
                if exc.kind != "permission-denied":
                    raise
                if command == "finish":
                    await peer.call(binding, "release_task", auth, parent=i)
                raise ServiceError("permission-denied") from None
            assert all("user_id" not in row for row in records["items"])
            return {
                "status": 200,
                "body": {"ids": [row["id"] for row in records["items"]]},
            }
        assert method == "get"
        if command == "crash":
            os._exit(3)
        if command == "conflict":
            raise ServiceError("revision-conflict")
        if command == "leak":
            return {"status": 200, "body": {"echo": context["user_context"]}}
        return {
            "status": 200,
            "body": {
                "provider": module,
                "marker": marker.read_text() if marker.exists() else None,
                "pending": subject in pending,
            },
        }

    await peer.run(module, "1.0.0", start, invoke, peer.stopping.wait)


if __name__ == "__main__":
    asyncio.run(main())
