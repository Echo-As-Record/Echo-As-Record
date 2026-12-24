"""独立授权的短录音转写；复用解码函数，不消费可编辑的布局记录。"""

import asyncio
import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile

if __package__:
    from src.tenon_rpc import Frame, Link, Rejected, connect

    from .audio_decoder import InvalidAudio, Segment, Tools, decode_async
    from .audio_layout import MAX_INPUT, ranges
    from .speech_contract import MAX_FRAMES
    from .speech_peer import SpeechSlot, pin
else:  # Tenon 独立交付包保留原有扁平布局。
    from audio_decoder import InvalidAudio, Segment, Tools, decode_async
    from audio_layout import MAX_INPUT, ranges
    from speech_contract import MAX_FRAMES
    from speech_peer import SpeechSlot, pin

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


class SpeechWorker:
    service = "demo.speech"

    def __init__(self, link: Link, tools: Tools, proof: str, peer: dict[str, str]):
        self.link = link
        self.tools = tools
        self.proof = proof
        self.lock = asyncio.Lock()
        self.job: asyncio.Task[None] | None = None
        self.peer = peer
        self.slot: SpeechSlot | None = None

    async def shutdown(self) -> None:
        # 只有宿主退出才关闭常驻槽位；接收新任务时只取消上次尝试。
        await self.cancel_job()
        if self.slot:
            await self.slot.close()

    def acceptance(self) -> Frame:
        args = {"proof": self.proof, "model": self.peer["model"]}
        if "mode" in self.peer:
            args.update(mode=self.peer["mode"], sha256=self.peer["sha256"])
        return args

    async def start(self, i: int, params: Frame) -> Frame:
        binding = self.link.binding
        if (
            not binding
            or params["service"] != self.service
            or params["version"] != "1.0"
            or params["method"] != "start"
            or params["caller"]["module"] != "ear.core.main"
            or not params["caller"]["instance"]
            or set(params["arguments"]) != {"ticket"}
        ):
            raise Rejected()
        async with self.lock:
            ctx = await self.link.call(
                binding,
                "accept",
                {"ticket": params["arguments"]["ticket"], **self.acceptance()},
                parent=i,
            )
            await self.cancel_job()
            self.job = asyncio.create_task(self.run(binding, ctx))
            return {"accepted": True}

    async def run(self, binding: str, ctx: Frame) -> None:
        auth = {"handle": ctx["handle"]}
        decoding = asyncio.Event()

        async def monitor() -> None:
            loop = asyncio.get_running_loop()
            heartbeat = loop.time() + 20
            while True:
                await asyncio.sleep(1)
                if loop.time() >= heartbeat:
                    await self.link.call(binding, "heartbeat", auth)
                    heartbeat = loop.time() + 20
                elif decoding.is_set():
                    # 检查不会续期或伪造读进度。撤权、失联或绑定变化使后台解码退出。
                    await self.link.call(binding, "check", auth)

        async def consume() -> None:
            scratch = Path(self.link.resources["runtime"])
            total = ctx["file_size_bytes"]
            if type(total) is not int or not 0 < total <= MAX_INPUT:
                raise InvalidAudio
            digest = hashlib.sha256()
            with TemporaryFile(dir=scratch) as source:
                offset = 0
                while offset < total:
                    window = await self.link.call(
                        binding, "next", auth | {"offset": offset}
                    )
                    data = await read_window(window, min(1024 * 1024, total - offset))
                    if source.write(data) != len(data):
                        raise OSError("partial write")
                    digest.update(data)
                    offset += len(data)
                receipt = auth | {"size": offset, "sha256": digest.hexdigest()}
                if await self.link.call(binding, "decode", receipt) != {
                    "admitted": True
                }:
                    raise Rejected()
                decoding.set()
                parts: list[Segment] = []

                def collect(segment: Segment) -> None:
                    if len(segment.pcm_s16le) != 2 * (
                        segment.after_frame - segment.first_frame
                    ):
                        raise InvalidAudio
                    if segment.after_frame > MAX_FRAMES or len(parts) >= 2:
                        raise InvalidAudio
                    parts.append(segment)

                start = datetime.fromisoformat(ctx["started_at"])
                span = datetime.fromisoformat(ctx["ended_at"]) - start
                tolerance = timedelta(microseconds=ctx["tolerance_us"])
                frames = await decode_async(
                    self.tools,
                    source,
                    ctx["media_type"],
                    total,
                    scratch,
                    collect,
                    (span, tolerance),
                )
            if [(part.first_frame, part.after_frame) for part in parts] != ranges(
                frames
            ):
                raise InvalidAudio
            rows = await self.candidates(binding, auth, start, frames, parts)
            await self.link.call(binding, "complete", receipt | {"records": rows})

        reason = None
        tasks = (asyncio.create_task(monitor()), asyncio.create_task(consume()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except InvalidAudio, OverflowError:
            reason = "invalid-input"
        except TimeoutError, Rejected, EOFError:
            reason = "interrupted"
        except OSError, ValueError, KeyError, TypeError, RuntimeError:
            reason = "processor-failed"
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        if reason:
            try:
                await self.link.call(binding, "fail", auth | {"reason": reason})
            except Rejected, OSError:
                pass

    async def cancel_job(self) -> None:
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
            self.job = None

    async def candidates(
        self,
        binding: str,
        auth: Frame,
        start: datetime,
        frames: int,
        parts: list[Segment],
    ) -> list[Frame]:
        async def approve(method: str, fields: Frame) -> None:
            if await self.link.call(binding, method, auth | fields) != {
                "admitted": True
            }:
                raise Rejected()

        async def admit(index: int, active: bool) -> None:
            await approve("window", {"index": index, "voiced": active})

        receipt = await self.link.call(binding, "recognize", auth | {"frames": frames})
        if receipt.get("admitted") is not True or set(receipt) != (
            {"admitted", "scope"} if "mode" in self.peer else {"admitted"}
        ):
            raise Rejected()
        if self.slot is None:
            self.slot = SpeechSlot(self.peer, Path(self.link.resources["runtime"]))
        return await self.slot.run(parts, start, admit, receipt.get("scope"))


async def main() -> None:
    link = await connect("ear.speech_input", "ear.core.main")
    pins = json.loads(Path("decoder.json").read_bytes())
    tools = Tools(Path(pins["ffmpeg_path"]), Path(pins["ffprobe_path"]))
    peer = json.loads(Path("peer.json").read_bytes())
    worker = SpeechWorker(
        link, tools, json.loads(Path("ear-delivery.json").read_bytes())["proof"], peer
    )

    async def initialize(settings: Frame) -> None:
        if settings or not link.binding:
            raise ValueError("expected Core")
        await asyncio.to_thread(tools.verify, pins)
        if (
            await asyncio.to_thread(
                pin, Path(peer["path"]), peer["model"], resident="mode" in peer
            )
            != peer
        ):
            raise ValueError("worker changed")

    await link.run(
        "demo.speech.main",
        "0.1.0",
        initialize,
        worker.start,
        link.stopping.wait,
        worker.shutdown,
    )


if __name__ == "__main__":
    asyncio.run(main())
