"""独立授权的短录音转写；复用解码函数，不消费可编辑的布局记录。"""

import asyncio
import json
from datetime import datetime
from pathlib import Path

from audio_decoder import InvalidAudio, Segment, Tools
from speech_contract import MAX_FRAMES
from speech_peer import pin, transcribe
from tenon_rpc import Frame, Link, Rejected, connect
from tenon_segments import SegmentWorker


class SpeechWorker(SegmentWorker):
    service = "demo.speech"

    def __init__(self, link: Link, tools: Tools, proof: str, peer: dict[str, str]):
        super().__init__(link, tools, proof)
        self.peer = peer

    def acceptance(self) -> Frame:
        return super().acceptance() | {"model": self.peer["model"]}

    def retain(self, parts: list[Segment], part: Segment) -> None:
        if part.after_frame > MAX_FRAMES or len(parts) >= 2:
            raise InvalidAudio
        parts.append(part)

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

        await approve("recognize", {"frames": frames})
        return await transcribe(
            self.peer, Path(self.link.resources["runtime"]), parts, start, admit
        )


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
        if await asyncio.to_thread(pin, Path(peer["path"]), peer["model"]) != peer:
            raise ValueError("worker changed")

    await link.run(
        "demo.speech.main",
        "0.1.0",
        initialize,
        worker.start,
        link.stopping.wait,
        worker.close,
    )


if __name__ == "__main__":
    asyncio.run(main())
