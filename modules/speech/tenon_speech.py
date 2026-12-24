"""独立授权的短录音转写；复用解码函数，不消费可编辑的布局记录。"""

import asyncio
import hashlib
import json
import re
import stat
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile

if __package__:
    from src.tenon_rpc import Frame, Link, Rejected, connect

    from .audio_decoder import InvalidAudio, Segment, Tools, decode_async
    from .audio_layout import MAX_INPUT, RATE, duration, ranges
    from .speech_contract import MAX_FRAMES, execution_proof, validate
    from .speech_peer import SpeechSlot, pin
else:  # Tenon 独立交付包保留原有扁平布局。
    from audio_decoder import InvalidAudio, Segment, Tools, decode_async
    from audio_layout import MAX_INPUT, RATE, duration, ranges
    from speech_contract import MAX_FRAMES, execution_proof, validate
    from speech_peer import SpeechSlot, pin

    from tenon_rpc import Frame, Link, Rejected, connect


STALLED = 45.0
MODEL_STALLED = 75.0


def delivery(root: Path) -> tuple[str, dict[str, str], dict[str, str]]:
    # 与装配时的 fingerprint 一致。配置只读取一次，不能用旧证明和替换后的入口。
    digest = hashlib.sha256()
    config: dict[str, bytes] = {}
    for path in sorted(root.iterdir()):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("invalid speech package entry")
        if path.name in ("ear-delivery.json", "peer.json", "decoder.json"):
            if info.st_size > 128 * 1024:
                raise ValueError("invalid speech configuration")
            config[path.name] = path.read_bytes()
            if path.name == "ear-delivery.json":
                continue
            content = hashlib.sha256(config[path.name]).digest()
        else:
            with path.open("rb") as file:
                content = hashlib.file_digest(file, "sha256").digest()
        digest.update(path.name.encode() + b"\0")
        digest.update(bytes([bool(info.st_mode & 0o100)]))
        digest.update(content)
    stamp = json.loads(config["ear-delivery.json"])
    if digest.hexdigest() != stamp["fingerprint"] or not re.fullmatch(
        "[0-9a-f]{64}", stamp["proof"]
    ):
        raise ValueError("invalid speech delivery")
    return (
        stamp["proof"],
        json.loads(config["peer.json"]),
        json.loads(config["decoder.json"]),
    )


class InputTooLarge(InvalidAudio):
    pass


class InvalidResult(ValueError):
    pass


def capture_clock(ctx: Frame) -> tuple[datetime, timedelta, timedelta]:
    size = ctx["file_size_bytes"]
    if (
        type(size) is not int
        or size <= 0
        or ctx["type"] != "audio"
        or ctx["format"] is not None
        or ctx["media_type"] not in ("audio/mp4", "audio/wav")
        or ctx["ended_at"] is None
    ):
        raise InvalidAudio
    start = datetime.fromisoformat(ctx["started_at"])
    span = datetime.fromisoformat(ctx["ended_at"]) - start
    if size > MAX_INPUT or span > timedelta(seconds=60.2):
        raise InputTooLarge
    device_mp4 = ctx["media_type"] == "audio/mp4" and ctx.get("device_capture") is True
    return start, span, timedelta(milliseconds=200 if device_mp4 else 1)


async def read_window(window: Frame, expected: int) -> bytes:
    address = window["endpoint"]
    if (
        not re.fullmatch("ear-task-[0-9a-f]{32}", address)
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
        self.proof = execution_proof(proof, peer)
        self.lock = asyncio.Lock()
        self.job: asyncio.Task[None] | None = None
        self.peer = peer
        self.slot: SpeechSlot | None = None

    async def shutdown(self) -> None:
        # 只有宿主退出才关闭常驻槽位；接收新任务时只取消上次尝试。
        await self.cancel_job()
        if self.slot:
            await self.slot.close()

    async def start(self, i: int, params: Frame) -> Frame:
        binding = self.link.binding
        if (
            not binding
            or params["service"] != self.service
            or params["version"] != "2.0"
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
                {"ticket": params["arguments"]["ticket"], "proof": self.proof},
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
                    await self.check(binding, auth)

        async def consume() -> None:
            # 只有原件读取、验证、进入识别和有序窗口重置时限；心跳与轮询不能续它。
            async with asyncio.timeout(STALLED) as deadline:
                await process(deadline)

        async def process(deadline: asyncio.Timeout) -> None:
            start, span, tolerance = capture_clock(ctx)
            scratch = Path(self.link.resources["runtime"])
            total = ctx["file_size_bytes"]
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
                    deadline.reschedule(asyncio.get_running_loop().time() + STALLED)
                receipt = auth | {"size": offset, "sha256": digest.hexdigest()}
                verified = await self.link.call(binding, "verify", receipt)
                if set(verified) != {"verified"} or verified["verified"] is not True:
                    raise InvalidResult
                deadline.reschedule(asyncio.get_running_loop().time() + STALLED)
                await self.check(binding, auth)
                decoding.set()
                parts: list[Segment] = []

                def collect(segment: Segment) -> None:
                    if (
                        type(segment.first_frame) is not int
                        or type(segment.after_frame) is not int
                        or not 0
                        <= segment.first_frame
                        < segment.after_frame
                        <= MAX_FRAMES
                        or len(segment.pcm_s16le)
                        != 2 * (segment.after_frame - segment.first_frame)
                        or len(parts) >= 2
                    ):
                        raise InvalidAudio
                    parts.append(segment)

                frames = await decode_async(
                    self.tools,
                    source,
                    ctx["media_type"],
                    total,
                    scratch,
                    collect,
                    (span, tolerance),
                )
            if (
                type(frames) is not int
                or not RATE <= frames <= MAX_FRAMES
                or abs(span - duration(frames)) > tolerance
                or [(part.first_frame, part.after_frame) for part in parts]
                != ranges(frames)
            ):
                raise InvalidAudio
            scope = ctx.get("scope") if "mode" in self.peer else None
            rows = await self.candidates(
                binding, auth, start, frames, parts, scope, deadline
            )
            await self.link.call(binding, "complete", receipt | {"records": rows})

        reason = None
        tasks = (asyncio.create_task(monitor()), asyncio.create_task(consume()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except InputTooLarge:
            reason = "input-too-large"
        except InvalidResult:
            reason = "invalid-result"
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

    async def check(self, binding: str, auth: Frame) -> None:
        if await self.link.call(binding, "check", auth) != {}:
            raise Rejected()

    async def candidates(
        self,
        binding: str,
        auth: Frame,
        start: datetime,
        frames: int,
        parts: list[Segment],
        scope: str | None,
        deadline: asyncio.Timeout,
    ) -> list[Frame]:
        voiced: list[bool] = []

        async def approve() -> None:
            await self.check(binding, auth)
            deadline.reschedule(asyncio.get_running_loop().time() + MODEL_STALLED)

        async def admit(index: int, active: bool) -> None:
            if (
                type(index) is not int
                or index != len(voiced)
                or index >= len(parts)
                or active is not bool(parts[index].pcm_s16le.strip(b"\0"))
            ):
                raise InvalidResult
            await approve()
            voiced.append(active)

        await approve()
        if self.slot is None:
            self.slot = SpeechSlot(self.peer, Path(self.link.resources["runtime"]))
        rows = await self.slot.run(parts, start, admit, scope)
        # 与逐窗检查分离：提交前按本次实际准入的窗口、模型和原件时钟重建整批。
        try:
            validate(rows, start, self.peer["model"], frames, voiced)
        except ValueError, TypeError, KeyError, OverflowError:
            raise InvalidResult from None
        return rows


async def main() -> None:
    link = await connect("ear.task_context", "ear.core.main")
    proof, peer, pins = delivery(Path.cwd())
    tools = Tools(Path(pins["ffmpeg_path"]), Path(pins["ffprobe_path"]))
    worker = SpeechWorker(link, tools, proof, peer)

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
        "0.2.0",
        initialize,
        worker.start,
        link.stopping.wait,
        worker.shutdown,
    )


if __name__ == "__main__":
    asyncio.run(main())
