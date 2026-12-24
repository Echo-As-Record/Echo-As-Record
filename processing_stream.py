"""Core 的单槽长任务：Tenon 负责准入，Linux 本机套接字只兑现已批准的一窗。"""

import asyncio
import hmac
import json
import os
import re
import secrets
import socket
import struct
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import timedelta
from typing import IO, cast

import audio_layout
import speech_contract as speech
from database import Database
from errors import ApiError
from processing import AUDIO, SEGMENTS, SPEECH, Processor
from processing_worker import (
    Claim,
    Result,
    authorized_source,
    fail_claim,
    finish,
    renew,
    stream_authorized,
)
from raw_models import RawData
from raw_storage import verified_file
from tenon_rpc import Frame, Link, Rejected

WINDOW = 1024 * 1024
WINDOW_TTL = 5.0
STALLED = 45.0
MAX_ATTEMPT = 30 * 60.0
_SCOPE_KEY = secrets.token_bytes(32)


def reuse_scope(claim: Claim, binding: str, instance: str) -> str:
    # 只比较同一授权代，不是凭据，不跨 Core 重启或 Tenon 重新绑定。
    identity = [
        claim.user_id,
        str(claim.policy_revision),
        *map(str, claim.delivery),
        binding,
        instance,
    ]
    return hmac.digest(_SCOPE_KEY, json.dumps(identity).encode(), "sha256").hex()


async def _blocking[T](fn: Callable[[], T]) -> T:
    # 取消协程不等于线程已经停止。关闭原件或交还槽位前，必须等在途 I/O 离开。
    job = asyncio.create_task(asyncio.to_thread(fn))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await job
        raise


@dataclass(frozen=True)
class Window:
    key: bytes
    size: int
    deadline: float


class Attempt:
    def __init__(
        self,
        db: Database,
        link: Link,
        claim: Claim,
        binding: str,
        raw: RawData,
        processor: Processor = AUDIO,
    ):
        self.db = db
        self.link = link
        self.claim = claim
        self.binding = binding
        self.raw = raw
        self.processor = processor
        self.target = (processor.service, processor.id, "1.0")
        self.decoding = False
        self.model: str | None = None
        self.resident = False
        self.frames = 0
        self.voiced: list[bool] = []
        self.ticket = secrets.token_urlsafe(32)
        self.handle = secrets.token_urlsafe(32)
        self.instance: str | None = None
        self.started = asyncio.Event()
        self.done = asyncio.Event()
        self.lock = asyncio.Lock()
        self.position = 0
        self.window: Window | None = None
        self.last_progress = time.monotonic()
        self.deadline = self.last_progress + MAX_ATTEMPT
        self.closed = False
        self.failure: str | None = None
        self.rows: list[dict[str, object]] | None = None
        # Linux 抽象地址随 socket 关闭自动释放；地址不是授权，也不是原件路径。
        self.endpoint = "ear-g1-" + secrets.token_hex(16)

    def current(self) -> bool:
        now = time.monotonic()
        return (
            not self.closed
            and not self.link.stopping.is_set()
            and self.link.select(*self.target) == self.binding
            and now < self.deadline
            and now - self.last_progress < (75.0 if self.frames else STALLED)
            and (self.window is None or now < self.window.deadline)
        )

    async def check(self, proof: str | None = None) -> None:
        if (
            not self.current()
            or not await asyncio.to_thread(
                stream_authorized, self.db, self.claim, proof
            )
            or not self.current()
        ):
            raise Rejected("source-unavailable")

    def abort(self, reason: str) -> None:
        self.failure = reason
        self.closed = True
        self.done.set()

    async def invoke(self, params: Frame) -> Frame:
        caller = params["caller"]
        instance = caller["instance"]
        args = params["arguments"]
        method = params["method"]
        if (
            params["service"] != self.processor.stream_service
            or params["version"] != "1.0"
            or caller["module"] != self.processor.id
            or not isinstance(instance, str)
            or not instance
            or not isinstance(args, dict)
            or not self.current()
            or self.done.is_set()
        ):
            raise Rejected()
        args = cast(Frame, args)
        if method == "accept":
            async with self.lock:
                fields_required = {"ticket", "proof"}
                if self.processor == SPEECH:
                    fields_required.add("model")
                    if "mode" in args:
                        fields_required.update({"mode", "sha256"})
                if (
                    self.instance is not None
                    or set(args) != fields_required
                    or args["ticket"] != self.ticket
                    or not isinstance(args["proof"], str)
                    or not re.fullmatch("[a-f0-9]{64}", args["proof"])
                ):
                    raise Rejected()
                proof = args["proof"]
                if self.processor == SPEECH:
                    if "mode" in args and args["mode"] != speech.RESIDENT:
                        raise Rejected()
                    try:
                        proof += speech.proof_suffix(
                            args["model"], args.get("mode"), args.get("sha256")
                        )
                    except ValueError:
                        raise Rejected() from None
                await self.check(proof)
                if self.processor == SPEECH:
                    self.model = args["model"]
                    self.resident = "mode" in args
                self.instance = instance
                fields = self.raw.model_dump(
                    mode="json", include={"started_at", "ended_at", "file_size_bytes"}
                )
                if self.processor in (SEGMENTS, SPEECH):
                    fields["media_type"] = self.raw.media_type
                    fields["tolerance_us"] = self.tolerance_us()
                return {"handle": self.handle, **fields}
        if instance != self.instance or args.get("handle") != self.handle:
            raise Rejected()
        # start 应答与模块工作协程可以竞争；没有成功交接绝不交付数据。
        if not self.started.is_set():
            try:
                async with asyncio.timeout(5):
                    await self.started.wait()
            except TimeoutError:
                raise Rejected("interrupted") from None
        async with self.lock:
            if self.done.is_set() or not self.current():
                raise Rejected("interrupted")
            if method == "heartbeat" and set(args) == {"handle"}:
                if (
                    not await asyncio.to_thread(
                        renew, self.db, self.claim, self.current
                    )
                    or not self.current()
                ):
                    raise Rejected("interrupted")
                return {}
            await self.check()
            if method == "next" and set(args) == {"handle", "offset"}:
                if (
                    type(args["offset"]) is not int
                    or args["offset"] != self.position
                    or self.window is not None
                    or self.position >= self.raw.file_size_bytes
                ):
                    raise Rejected("invalid-input")
                size = min(WINDOW, self.raw.file_size_bytes - self.position)
                self.window = Window(
                    secrets.token_bytes(32), size, time.monotonic() + WINDOW_TTL
                )
                return {
                    "endpoint": self.endpoint,
                    "key": self.window.key.hex(),
                    "size": size,
                }
            if self.processor in (SEGMENTS, SPEECH):
                if (
                    method == "decode"
                    and set(args) == {"handle", "size", "sha256"}
                    and not self.decoding
                ):
                    if not self.received(args):
                        self.abort("invalid-result")
                        raise Rejected("invalid-result")
                    self.decoding = True
                    self.last_progress = time.monotonic()
                    return {"admitted": True}
                if self.processor == SPEECH and self.decoding:
                    if (
                        method == "recognize"
                        and not self.frames
                        and set(args) == {"handle", "frames"}
                    ):
                        n = args["frames"]
                        if (
                            type(n) is not int
                            or not audio_layout.RATE <= n <= speech.MAX_FRAMES
                            or self.raw.ended_at is None
                            or abs(
                                self.raw.ended_at
                                - self.raw.started_at
                                - audio_layout.duration(n)
                            )
                            > timedelta(microseconds=self.tolerance_us())
                        ):
                            raise Rejected("invalid-input")
                        self.frames = n
                        self.last_progress = time.monotonic()
                        if self.resident:
                            return {
                                "admitted": True,
                                "scope": reuse_scope(
                                    self.claim, self.binding, instance
                                ),
                            }
                        return {"admitted": True}
                    if (
                        method == "window"
                        and self.frames
                        and set(args) == {"handle", "index", "voiced"}
                    ):
                        index = args["index"]
                        if (
                            type(index) is not int
                            or type(args["voiced"]) is not bool
                            or index != len(self.voiced)
                            or index >= len(audio_layout.ranges(self.frames))
                        ):
                            raise Rejected("invalid-input")
                        self.voiced.append(args["voiced"])
                        self.last_progress = time.monotonic()
                        return {"admitted": True}
                if method == "check" and self.decoding and set(args) == {"handle"}:
                    return {}
                if (
                    method == "fail"
                    and set(args) == {"handle", "reason"}
                    and args["reason"]
                    in ("invalid-input", "interrupted", "processor-failed")
                ):
                    self.abort(args["reason"])
                    return {}
            if method == "fail" and set(args) == {"handle"}:
                self.abort("processor-failed")
                return {}
            if method == "complete":
                try:
                    self.rows = self.validate(args)
                except (
                    TypeError,
                    ValueError,
                    KeyError,
                    OverflowError,
                    AttributeError,
                    RecursionError,
                ):
                    self.abort("invalid-result")
                    raise Rejected("invalid-result") from None
                self.done.set()
                # 只表示候选已收到；持久结果由 Core 的任务事务决定。
                return {"received": True}
            raise Rejected()

    def tolerance_us(self) -> int:
        return (
            200_000
            if self.raw.source_type in ("phone", "desktop")
            and self.raw.media_type == "audio/mp4"
            else 1_000
        )

    def received(self, args: Frame) -> bool:
        return (
            self.position == self.raw.file_size_bytes
            and self.window is None
            and type(args["size"]) is int
            and args["size"] == self.position
            and args["sha256"] == self.raw.sha256
        )

    def _validate_layout(self, rows: list[object]) -> None:
        if not self.decoding or len(rows) != 1 or self.raw.ended_at is None:
            raise ValueError
        item = Result.model_validate(rows[0])
        if (
            item.type != "audio_layout"
            or item.format != audio_layout.FORMAT
            or item.evidence != "computed"
            or not item.data
        ):
            raise ValueError
        frames = item.data.get("frames")
        if type(frames) is not int:
            raise ValueError
        expected = audio_layout.layout(self.raw.started_at, frames)
        end = self.raw.started_at + audio_layout.duration(frames)
        if (
            item.started_at != self.raw.started_at
            or item.ended_at != end
            or abs(self.raw.ended_at - end)
            > timedelta(microseconds=self.tolerance_us())
            or json.dumps(item.data, sort_keys=True, allow_nan=False)
            != json.dumps(expected, sort_keys=True)
        ):
            raise ValueError

    def validate(self, args: Frame) -> list[dict[str, object]]:
        if set(args) != {"handle", "size", "sha256", "records"} or not self.received(
            args
        ):
            raise ValueError
        # 0 或 1 条小结果；只约束类型、时间范围与证据，不把处理器的显示文案写进 Core。
        rows = args["records"]
        if not isinstance(rows, list):
            raise TypeError
        rows = cast(list[object], rows)
        if self.processor == SPEECH:
            if not self.model or not self.decoding or not self.frames:
                raise ValueError
            typed = cast(list[Frame], rows)
            speech.validate(
                typed, self.raw.started_at, self.model, self.frames, self.voiced
            )
            return typed
        if self.processor == SEGMENTS:
            self._validate_layout(rows)
            return cast(list[dict[str, object]], args["records"])
        if len(rows) > 1:
            raise ValueError
        if rows:
            candidate = Result.model_validate(rows[0])
            if (
                candidate.type != "audio_integrity"
                or candidate.evidence != "computed"
                or candidate.format is not None
                or candidate.started_at != self.raw.started_at
                or candidate.ended_at != self.raw.ended_at
            ):
                raise ValueError
        return cast(list[dict[str, object]], args["records"])

    async def deliver(self, peer: socket.socket, stream: IO[bytes]) -> None:
        # 同 UID 只是一道本机检查，真正的窗口资格来自经 Tenon 交付的一次性密钥。
        creds = peer.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        if struct.unpack("3i", creds)[1] != os.getuid():
            return
        loop = asyncio.get_running_loop()
        key = b""
        async with asyncio.timeout(2):
            while len(key) < 32:
                more = await loop.sock_recv(peer, 32 - len(key))
                if not more:
                    return
                key += more
        async with self.lock:
            window = self.window
            if not window or not hmac.compare_digest(key, window.key):
                return
            try:
                async with asyncio.timeout(
                    max(0.0, window.deadline - time.monotonic())
                ):
                    await self.check()
                    data = await _blocking(lambda: stream.read(window.size))
                    if len(data) != window.size:
                        raise OSError("short window")
                    await self.check()
                    await loop.sock_sendall(peer, data)
                    self.position += window.size
                    self.last_progress = time.monotonic()
            except Rejected, OSError:
                self.abort("interrupted")
            finally:
                self.window = None

    async def serve(self, listener: socket.socket, stream: IO[bytes]) -> None:
        loop = asyncio.get_running_loop()
        while not self.done.is_set():
            peer, _ = await loop.sock_accept(listener)
            with peer:
                peer.setblocking(False)
                try:
                    await self.deliver(peer, stream)
                except OSError:
                    # 未证明持票的本地连接断开不能消费合法窗口。
                    continue

    async def transfer(self, stream: IO[bytes]) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.setblocking(False)
            listener.bind("\0" + self.endpoint)
            listener.listen(4)
            result = await self.link.call(
                self.binding, "start", {"ticket": self.ticket}, target=self.target
            )
            if (
                set(result) != {"accepted"}
                or result["accepted"] is not True
                or not self.instance
            ):
                raise Rejected("invalid-result")
            self.started.set()
            server = asyncio.create_task(self.serve(listener, stream))
            try:
                while not self.done.is_set():
                    try:
                        await asyncio.wait_for(self.done.wait(), timeout=1)
                    except TimeoutError:
                        if server.done():
                            raise Rejected("interrupted")
                        await self.check()
            finally:
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)


class StreamLane:
    """恰好一个长任务槽。短任务有自己的独立派发循环。"""

    def __init__(self, db: Database, link: Link, processor: Processor = AUDIO):
        self.processor = processor
        self.db = db
        self.link = link
        self.active: Attempt | None = None

    async def invoke(self, params: Frame) -> Frame:
        if self.active is None:
            raise Rejected()
        return await self.active.invoke(params)

    async def dispatch(self, claim: Claim, binding: str) -> None:
        try:
            if (
                self.active
                or claim.task.processor != self.processor.id
                or claim.task.processor_version != self.processor.version
            ):
                raise Rejected("processor-unavailable")
            raw = await asyncio.to_thread(authorized_source, self.db, claim)
            if not raw or not self.processor.matches(raw):
                raise Rejected("source-unavailable")
            if raw.file_size_bytes == 0 or (
                self.processor in (SEGMENTS, SPEECH) and raw.ended_at is None
            ):
                raise Rejected("invalid-input")
            if (
                self.processor == SPEECH
                and raw.ended_at
                and (raw.ended_at - raw.started_at) > timedelta(seconds=60.2)
            ):
                raise Rejected("input-too-large")
            cap = (
                audio_layout.MAX_INPUT
                if self.processor in (SEGMENTS, SPEECH)
                else 512 * 1024 * 1024
            )
            if raw.file_size_bytes > min(self.db.max_upload_bytes, cap):
                raise Rejected("input-too-large")
            attempt = Attempt(self.db, self.link, claim, binding, raw, self.processor)
            self.active = attempt
            try:
                with ExitStack() as stack:
                    stream = await _blocking(
                        lambda: stack.enter_context(verified_file(self.db, raw))
                    )
                    await attempt.check()
                    await attempt.transfer(stream)
                if attempt.failure:
                    raise Rejected(attempt.failure)
                if attempt.rows is None or not attempt.current():
                    raise Rejected("interrupted")
                rows = attempt.rows
                if not await _blocking(
                    lambda: finish(self.db, claim, rows, attempt.current)
                ):
                    raise Rejected("interrupted")
            finally:
                attempt.closed = True
                attempt.started.set()
                self.active = None
        except Rejected as exc:
            reason = (
                exc.kind
                if exc.kind
                in {
                    "invalid-input",
                    "input-too-large",
                    "invalid-result",
                    "processor-failed",
                    "processor-unavailable",
                    "source-unavailable",
                }
                else "interrupted"
            )
            await asyncio.to_thread(fail_claim, self.db, claim, reason)
        except OSError, ApiError:
            await asyncio.to_thread(fail_claim, self.db, claim, "source-unavailable")
