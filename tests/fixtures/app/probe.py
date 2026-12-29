"""仅供隔离验收：受控读取、私有标记、合成 Blob 与故障注入。"""

import asyncio
import base64
import hashlib
import io
import os
import tomllib
import zipfile
from pathlib import Path

from tenon_sdk import Frame, Pipe, ServiceError, Session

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
    if minimum == "3.1":
        requested = {p for permissions in CONTEXT_31.values() for p in permissions}
        app["requested_permissions"].extend(sorted(requested))
        for method, permissions in CONTEXT_31.items():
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
        assert set(envelope) == fields
        if method in CONTEXT_31:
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
