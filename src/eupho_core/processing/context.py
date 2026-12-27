"""单次、单原件的处理任务上下文。原件走单次本地字节流，控制调用走 Tenon。"""

import asyncio
import hmac
import os
import secrets
import socket
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, cast

from src.tenon_rpc import Frame, Link, Rejected

from ..database import Database
from ..raw_data.models import RawData
from .registry import MAX_ATTEMPT, TASK_SERVICE, TASK_VERSION, Processor
from .staging import Candidates
from .worker import ClaimedTask

BLOCK_SIZE = 64 * 1024  # 内部 I/O 粒度，不是协议字段。
OPEN_TIMEOUT = 5.0
BLOCK_TIMEOUT = 5.0


async def blocking[T](fn: Callable[[], T]) -> T:
    # 取消协程不等于线程已经停止。关闭原件或交还槽位前，必须等在途 I/O 离开。
    job = asyncio.create_task(asyncio.to_thread(fn))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await job
        raise


class Transfer[T: ClaimedTask]:
    service = TASK_SERVICE
    prefix = "eupho-task-"

    def __init__(
        self,
        db: Database,
        link: Link,
        claim: T,
        binding: str,
        raw: RawData,
        processor: Processor,
    ):
        self.db = db
        self.link = link
        self.claim = claim
        self.binding = binding
        self.raw = raw
        self.target = (processor.service, processor.id, processor.spec.version)
        self.verified = False
        self.handle = secrets.token_urlsafe(32)
        self.instance: str | None = None
        self.started = asyncio.Event()
        self.done = asyncio.Event()
        self.lock = asyncio.Lock()
        self.position = 0
        self.opened = False
        self.stream_key: bytes | None = None
        self.open_timer: asyncio.TimerHandle | None = None
        self.deadline = time.monotonic() + MAX_ATTEMPT
        self.closed = False
        self.failure: str | None = None
        self.staged: Candidates | None = None
        self.rows: Candidates | None = None
        self.endpoint = self.prefix + secrets.token_hex(16)

    def current(self) -> bool:
        now = time.monotonic()
        return (
            not self.closed
            and not self.link.stopping.is_set()
            and self.link.select(*self.target) == self.binding
            and now < self.deadline
            and (
                self.open_timer is None
                or asyncio.get_running_loop().time() < self.open_timer.when()
            )
        )

    def authorized(self) -> bool:
        raise NotImplementedError

    def measure(self, record: Frame) -> int:
        raise NotImplementedError

    def rejection(self, args: Frame) -> Frame:
        raise Rejected()

    async def ensure_active(self) -> None:
        if (
            not self.current()
            or not await asyncio.to_thread(self.authorized)
            or not self.current()
        ):
            raise Rejected("source-unavailable")

    def metadata(self) -> Frame:
        # 只交付当前原件的解析必需字段；不交付账号、路径、文件名、备注或期望摘要。
        return self.raw.model_dump(
            mode="json",
            include={
                "type",
                "format",
                "media_type",
                "started_at",
                "ended_at",
                "timezone",
                "file_size_bytes",
            },
        )

    def abort(self, reason: str) -> None:
        self.failure = reason
        self.closed = True
        self.done.set()

    def _discard_key(self) -> None:
        if self.open_timer is not None:
            self.open_timer.cancel()
            self.open_timer = None
        self.stream_key = None

    async def invoke(self, params: Frame) -> Frame:
        caller = params["caller"]
        instance = caller["instance"]
        args = params["arguments"]
        method = params["method"]
        if (
            params["service"] != self.service
            or params["version"] != TASK_VERSION
            or caller["module"] != self.target[1]
            or not isinstance(instance, str)
            or not instance
            or not isinstance(args, dict)
            or not self.current()
            or self.done.is_set()
        ):
            raise Rejected()
        args = cast(Frame, args)
        if (
            method not in ("open", "emit", "complete", "reject", "fail")
            or args.get("handle") != self.handle
        ):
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
            if self.instance not in (None, instance):
                raise Rejected()
            if method != "emit":
                await self.ensure_active()
            # 同一把锁内完成首次实例绑定和操作；无效方法/参数不能抢占绑定。
            result = await self._operate(method, args)
            self.instance = instance
            return result

    async def _operate(self, method: str, args: Frame) -> Frame:
        if method == "open" and set(args) == {"handle"}:
            if self.opened or not self.raw.file_size_bytes:
                raise Rejected("invalid-input")
            self.opened = True
            self.stream_key = secrets.token_bytes(32)
            self.open_timer = asyncio.get_running_loop().call_later(
                OPEN_TIMEOUT, self.abort, "interrupted"
            )
            return {
                "endpoint": self.endpoint,
                "key": self.stream_key.hex(),
                "size": self.raw.file_size_bytes,
            }
        if (
            method == "fail"
            and set(args) == {"handle", "reason"}
            and args["reason"]
            in (
                "invalid-input",
                "interrupted",
                "processor-failed",
                "input-too-large",
                "invalid-result",
            )
        ):
            self.abort(args["reason"])
            return {}
        if method == "reject":
            return self.rejection(args)
        if method in ("emit", "complete"):
            try:
                if method == "emit":
                    return await self._emit(args)
                self.rows = self.validate(args)
            except asyncio.CancelledError:
                # 回执丢失时不允许在这次尝试里继续追加或提交。
                self.abort("interrupted")
                raise
            except OSError:
                self.abort("interrupted")
                raise Rejected("interrupted") from None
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

    def received(self, args: Frame) -> bool:
        return (
            self.position == self.raw.file_size_bytes
            and type(args["size"]) is int
            and args["size"] == self.position
            and args["sha256"] == self.raw.sha256
        )

    def candidates(self) -> Candidates:
        if self.staged is None:
            self.staged = Candidates(
                self.claim.claim_id, Path(self.link.resources["runtime"])
            )
        return self.staged

    async def _emit(self, args: Frame) -> Frame:
        if set(args) != {"handle", "record"} or not isinstance(args["record"], dict):
            raise ValueError("expected a single record")
        staged = self.candidates()
        record = cast(Frame, args["record"])
        await blocking(lambda: staged.append(record, self.measure))
        if not self.current() or self.done.is_set():
            raise OSError("attempt ended while emitting")
        return {"received": True}

    def validate(self, args: Frame) -> Candidates:
        if set(args) != {"handle", "size", "sha256"} or not self.received(args):
            raise ValueError("incomplete input or invalid completion")
        rows = self.candidates()
        rows.seal()
        return rows

    def start_arguments(self) -> Frame:
        return {"handle": self.handle, "input": self.metadata()}

    async def close(self) -> None:
        # 宿主取消、断连或 RPC 失败时，后台写入仍可能持有文件；等它离开再回收。
        self.closed = True
        self.started.set()
        async with self.lock:
            self._discard_key()
            if self.staged is not None:
                self.staged.close()

    async def deliver(self, peer: socket.socket, stream: IO[bytes]) -> bool:
        """未通过认证的连接不消费凭据。认证通过后不可重连，无论发送是否完成。"""
        creds = peer.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
        )
        if struct.unpack("3i", creds)[1] != os.getuid():
            return False
        loop = asyncio.get_running_loop()
        key = b""
        async with asyncio.timeout(2):
            while len(key) < 32:
                more = await loop.sock_recv(peer, 32 - len(key))
                if not more:
                    return False
                key += more
        async with self.lock:
            if self.stream_key is None or not hmac.compare_digest(key, self.stream_key):
                return False
            if self.done.is_set() or not self.current():
                return False
            self._discard_key()
        # 不持有控制锁等待慢读端：允许及时打回、失败、取消和分块暂存。
        try:
            await self.ensure_active()
            while self.position < self.raw.file_size_bytes:
                if self.done.is_set() or not self.current():
                    raise Rejected("interrupted")
                size = min(BLOCK_SIZE, self.raw.file_size_bytes - self.position)
                async with asyncio.timeout(
                    min(BLOCK_TIMEOUT, self.deadline - time.monotonic())
                ):
                    data = await blocking(lambda count=size: stream.read(count))
                    if len(data) != size or self.done.is_set() or not self.current():
                        raise Rejected("interrupted")
                    await loop.sock_sendall(peer, data)
                    self.position += size
        except Rejected, OSError:
            if not self.done.is_set():
                self.abort("interrupted")
        return True

    async def serve(self, listener: socket.socket, stream: IO[bytes]) -> None:
        loop = asyncio.get_running_loop()
        while not self.done.is_set():
            peer, _ = await loop.sock_accept(listener)
            with peer:
                peer.setblocking(False)
                try:
                    if await self.deliver(peer, stream):
                        # 先关闭连接交付 EOF，随后仅等待控制通道的终态。
                        listener.close()
                        break
                except OSError:
                    # 认证前对端超时、断开，仍由原来的开流期限兜底。
                    continue
        await self.done.wait()

    async def transfer(self, stream: IO[bytes]) -> None:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.setblocking(False)
            listener.bind("\0" + self.endpoint)
            listener.listen(4)
            result = await self.link.call(
                self.binding,
                "start",
                self.start_arguments(),
                target=self.target,
            )
            if set(result) != {"accepted"} or result["accepted"] is not True:
                raise Rejected("invalid-result")
            self.started.set()
            server = asyncio.create_task(self.serve(listener, stream))
            finished = asyncio.create_task(self.done.wait())
            try:
                # 绑定失效由 ProcessorRuntime 取消通道。空闲时不轮询或访问数据库。
                await asyncio.wait(
                    (server, finished),
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=max(0, self.deadline - time.monotonic()),
                )
                if not self.done.is_set():
                    raise Rejected("interrupted")
            finally:
                server.cancel()
                finished.cancel()
                await asyncio.gather(server, finished, return_exceptions=True)
