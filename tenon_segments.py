"""G2 独立音频分段模块；不接收用户路径，不调用识别器，不发布部分结果。"""

import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile

from audio_decoder import InvalidAudio, Segment, Tools, decode_async
from audio_layout import FORMAT, MAX_INPUT, duration, instant, layout, ranges
from tenon_audio import read_window
from tenon_rpc import Frame, Link, Rejected, connect


class SegmentWorker:
    service = "demo.audio_segments"

    def acceptance(self) -> Frame:
        return {"proof": self.proof}

    def retain(self, parts: list[Segment], part: Segment) -> None:
        # G2 不把 PCM 留在内存里；G3 子类仅暂存前两窗。
        return None

    async def candidates(
        self,
        binding: str,
        auth: Frame,
        start: datetime,
        frames: int,
        parts: list[Segment],
    ) -> list[Frame]:
        return [
            {
                "type": "audio_layout",
                "format": FORMAT,
                "evidence": "computed",
                "started_at": instant(start),
                "ended_at": instant(start + duration(frames)),
                "data": layout(start, frames),
            }
        ]

    def __init__(self, link: Link, tools: Tools, proof: str):
        self.link = link
        self.tools = tools
        self.proof = proof
        self.lock = asyncio.Lock()
        self.job: asyncio.Task[None] | None = None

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
            await self.close()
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
                spans: list[tuple[int, int]] = []
                parts: list[Segment] = []

                def collect(segment: Segment) -> None:
                    # 后续识别适配器在此处接收单窗 PCM；G2 仅记录已核对过的帧区间。
                    if len(segment.pcm_s16le) != 2 * (
                        segment.after_frame - segment.first_frame
                    ):
                        raise InvalidAudio
                    spans.append((segment.first_frame, segment.after_frame))
                    self.retain(parts, segment)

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
            if spans != ranges(frames):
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

    async def close(self) -> None:
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
            self.job = None


async def main() -> None:
    link = await connect("ear.decode_input", "ear.core.main")
    pins = json.loads(Path("decoder.json").read_bytes())
    tools = Tools(Path(pins["ffmpeg_path"]), Path(pins["ffprobe_path"]))
    worker = SegmentWorker(
        link, tools, json.loads(Path("ear-delivery.json").read_bytes())["proof"]
    )

    async def initialize(settings: Frame) -> None:
        if settings or not link.binding:
            raise ValueError("expected Core")
        await asyncio.to_thread(tools.verify, pins)

    await link.run(
        "demo.segments.main",
        "0.1.0",
        initialize,
        worker.start,
        link.stopping.wait,
        worker.close,
    )


if __name__ == "__main__":
    asyncio.run(main())
