"""仅供隔离验收：受控读取、私有标记、合成 Blob 与故障注入。"""

import asyncio
import base64
import hashlib
import io
import os
import tomllib
import zipfile
from contextlib import suppress
from pathlib import Path

from tenon_sdk import Frame, Pipe, RpcError, ServiceError, Session

CONTEXT_31 = {
    "read_processors": ["processing.read"],
    "read_processing": ["processing.read"],
    "get_processing": ["processing.read"],
    "read_raw_data": ["raw_data.read_metadata"],
    "get_raw_data": ["raw_data.read_metadata"],
    "submit_processing": ["processing.submit"],
    "preview_processing_batch": ["processing.read", "raw_data.read_metadata"],
    "submit_processing_batch": [
        "processing.read",
        "raw_data.read_metadata",
        "processing.submit",
    ],
}
CONTEXT_32 = {
    "get_record": ["records.read"],
    "update_record": ["records.read", "records.update"],
    "delete_record": ["records.delete"],
    "read_record_types": ["records.read"],
    "read_record_formats": ["records.read"],
    "get_record_format": ["records.read"],
    "record_stats": ["records.read"],
    "raw_data_stats": ["raw_data.read_metadata"],
    "processing_stats": ["processing.read"],
    "open_raw_data": ["raw_data.read_content"],
    "put_raw_data": ["raw_data.create"],
}


async def raw_file(
    peer: Session, binding: str, parent: int, envelope: Frame, source: Pipe | None
) -> Frame:
    """下载只保留计数和摘要；上传把业务附件转给另一条独立 Pipe。"""
    direction = "send" if source else "receive"
    with await peer.create_pipe(binding, direction) as pipe:
        request = envelope["input"] | {"pipe_id": pipe.pipe_id}

        async def stream() -> Frame:
            size = 0
            digest = hashlib.sha256()
            with pipe:
                while chunk := await (source or pipe).read(32767):
                    digest.update(chunk)
                    size += len(chunk)
                    if source:
                        await pipe.write(chunk)
            return {"size": size, "sha256": digest.hexdigest()}

        job = asyncio.create_task(stream())
        confirmed = False
        try:
            async with asyncio.timeout(8):
                result = await peer.call(
                    binding,
                    envelope["method"],
                    {"user_context": envelope["user_context"], "request": request},
                    parent=parent,
                )
                confirmed = True
                measured = await job
            if source:
                info = envelope["input_file"]
                assert measured == {"size": info["size"], "sha256": info["sha256"]}
                assert measured["size"] == result["file_size_bytes"]
            else:
                assert measured["size"] == result["size"]
            assert measured["sha256"] == result["sha256"]
            return {"status": 200, "body": result}
        except RpcError as exc:
            if exc.kind:
                return {"error": {"code": exc.kind, "message": "原件请求失败"}}
            raise
        finally:
            if not job.done():
                job.cancel()
            pipe.close()
            await asyncio.gather(job, return_exceptions=True)
            if not confirmed:
                with suppress(RpcError, TimeoutError):
                    async with asyncio.timeout(0.5):
                        await peer.cancel_pipe(pipe.pipe_id)


def bundle() -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr(
            zipfile.ZipInfo("index.html"), b"<!doctype html><title>Probe</title>"
        )
    return raw.getvalue()


def metadata(data: bytes) -> Frame:
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def description() -> Frame:
    return {
        "frontend": {"default": {"runtime": "1.0", **metadata(bundle())}},
        "requested_permissions": ["records.read"],
        "egress_scopes": [],
        "exports": {
            "scan": {"permissions": ["records.read"]},
            "get": {},
            "mark": {},
            "blob": {},
            "defer": {"permissions": ["records.read"]},
        },
    }


async def main() -> None:
    peer = await Session.stdio()
    manifest = tomllib.loads(Path("package.toml").read_text())
    module = f"lab.{manifest['package']['id']}.main"
    minimum = manifest["modules"][0]["requires"][0]["version"]
    app = description()
    methods: dict[str, list[str]] = {}
    if minimum == "3.3":
        methods = {"record_histogram": ["records.read"]}
    elif minimum in ("3.1", "3.2"):
        methods = CONTEXT_31 | CONTEXT_32 if minimum == "3.2" else CONTEXT_31
    if methods:
        requested = {p for permissions in methods.values() for p in permissions}
        app["requested_permissions"] = sorted(requested | {"records.read"})
        for method, permissions in methods.items():
            app["exports"][method] = {"permissions": permissions}
    writers: set[asyncio.Task[None]] = set()

    async def start(config: Frame) -> None:
        assert not config and peer.snapshot("eupho.context") is not None

    async def write(pipe: Pipe, data: bytes) -> None:
        with pipe:
            try:
                await pipe.write(data)
            except BrokenPipeError:
                pass

    async def invoke(i: int, params: Frame) -> Frame:
        binding = peer.select("eupho.context", "eupho.core.main", minimum)
        envelope = params["arguments"]
        if (
            not binding
            or params["caller"]["module"] != "eupho.core.main"
            or not params["caller"]["instance"]
            or params["service"] != "eupho.app"
            or params["version"] != "3.0"
        ):
            raise ServiceError("permission-denied")

        async def endpoint(pipe_id: str, direction: str) -> Pipe:
            return await peer.accept_pipe(
                pipe_id,
                caller=params["caller"],
                service=params["service"],
                version=params["version"],
                direction=direction,
            )

        def deliver(pipe: Pipe, data: bytes) -> None:
            job = asyncio.create_task(write(pipe, data))
            writers.add(job)
            job.add_done_callback(writers.discard)

        if params["method"] == "describe" and envelope == {}:
            return app
        if params["method"] == "get_frontend" and envelope["entry"] == "default":
            deliver(await endpoint(envelope["pipe_id"], "receive"), bundle())
            return {"accepted": True}
        method = envelope.get("method")
        if params["method"] != "call" or method not in app["exports"]:
            raise ServiceError("permission-denied")
        args, subject = envelope["input"], envelope["subject"]
        marker = Path(peer.resources["data"]) / subject
        if method == "blob":
            content = b"probe"
            mime = "application/octet-stream"
            if args.get("png"):
                content = base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGOQTPEGAAFiAMkwh4g2AAAAAElFTkSuQmCC"
                )
                mime = "image/png"
            if source := envelope.get("input_file"):
                body = bytearray()
                with await endpoint(source["pipe_id"], "send") as reader:
                    while chunk := await reader.read(65536):
                        body.extend(chunk)
                content = bytes(body)
                assert (
                    source["size"] == len(content)
                    and source["sha256"] == hashlib.sha256(content).hexdigest()
                )
            if "output_file" not in envelope:
                return {"status": 200, "body": metadata(content)}
            writer = await endpoint(envelope["output_file"]["pipe_id"], "receive")
            deliver(writer, content[:-1] if args.get("truncate") else content)
            return {
                "status": 200,
                "file": {"media_type": mime, **metadata(content)},
            }
        fields = {"input", "subject", "method"}
        if app["exports"][method].get("permissions"):
            fields.add("user_context")
        if method == "put_raw_data":
            assert set(envelope) == fields | {"input_file"}
            with await endpoint(
                envelope["input_file"]["pipe_id"], "send"
            ) as source_pipe:
                return await raw_file(peer, binding, i, envelope, source_pipe)
        assert set(envelope) == fields
        if method == "open_raw_data":
            return await raw_file(peer, binding, i, envelope, None)
        if method in methods:
            result = await peer.call(
                binding,
                method,
                args | {"user_context": envelope["user_context"]},
                parent=i,
            )
            return {"status": 200, "body": result}
        if method == "mark":
            marker.write_text(args["request_id"])
            return {"status": 200, "body": {"echo": args}}
        if method == "defer":
            return {"status": 202, "body": {"pending": True}}
        if method == "scan":
            records = await peer.call(
                binding,
                "read_records",
                {"user_context": envelope["user_context"], "filter": {}},
                parent=i,
            )
            assert all("user_id" not in row for row in records["items"])
            return {
                "status": 200,
                "body": {"ids": [row["id"] for row in records["items"]]},
            }
        assert method == "get"
        if args.get("command") == "crash":
            os._exit(3)
        if args.get("command") == "conflict":
            return {"error": {"code": "stale-marker", "message": "内容已变化"}}
        if args.get("command") == "leak":
            return {"status": 200, "body": {"echo": subject}}
        return {
            "status": 200,
            "body": {
                "provider": module,
                "marker": marker.read_text() if marker.exists() else None,
            },
        }

    await peer.run(module, "1.0.0", start, invoke, peer.stopping.wait)


if __name__ == "__main__":
    asyncio.run(main())
