"""单次、单原件的处理任务上下文。原件走 Tenon Pipe，控制调用走 RPC。"""

import asyncio
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, cast

from tenon_sdk import Pipe, RpcError

from src.tenon_rpc import Frame, Link, Rejected

from ..database import Database
from ..raw_data.models import RawData
from .registry import MAX_ATTEMPT, TASK_SERVICE, TASK_VERSION, Processor
from .staging import Candidates
from .worker import ClaimedTask

BLOCK_SIZE = 64 * 1024  # 内部 I/O 粒度，不是协议字段。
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
        self.pipe: Pipe | None = None
        self.pipe_ready = asyncio.Event()
        self.deadline = time.monotonic() + MAX_ATTEMPT
        self.closed = False
        self.failure: str | None = None
        self.staged: Candidates | None = None
        self.rows: Candidates | None = None

    def current(self) -> bool:
        now = time.monotonic()
        return (
            not self.closed
            and not self.link.stopping.is_set()
            and self.link.select(*self.target) == self.binding
            and now < self.deadline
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

    def _close_pipe(self) -> None:
        if self.pipe is not None:
            self.pipe.close()
            self.pipe = None

    async def _open(self, args: Frame, caller: Frame) -> Frame:
        pipe_id = args.get("pipe_id")
        if (
            set(args) != {"handle", "pipe_id"}
            or not isinstance(pipe_id, str)
            or not pipe_id.strip()
            or self.opened
            or not self.raw.file_size_bytes
        ):
            raise Rejected("invalid-input")
        # 领取结果未知也不能重开。SDK 同时核对真实调用实例、服务、版本和创建者方向。
        self.opened = True
        try:
            self.pipe = await self.link.accept_pipe(
                pipe_id,
                caller=caller,
                service=self.service,
                version=TASK_VERSION,
                direction="receive",
            )
        except asyncio.CancelledError:
            self.abort("interrupted")
            raise
        except RpcError, OSError, ValueError:
            self.abort("interrupted")
            raise Rejected("interrupted") from None
        if not self.current() or self.done.is_set():
            self._close_pipe()
            self.abort("interrupted")
            raise Rejected("interrupted")
        self.pipe_ready.set()
        return {"size": self.raw.file_size_bytes}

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
            if method == "open":
                result = await self._open(args, caller)
            else:
                result = await self._operate(method, args)
            self.instance = instance
            return result

    async def _operate(self, method: str, args: Frame) -> Frame:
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
            self._close_pipe()
            if self.staged is not None:
                self.staged.close()

    async def deliver(self, stream: IO[bytes]) -> None:
        # 不能持有控制锁等待读端，也不能让 open 等待整个文件写完才返回。
        await self.pipe_ready.wait()
        pipe = self.pipe
        if pipe is None or self.done.is_set():
            return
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
                    await pipe.write(data)
                    self.position += size
        except Rejected, OSError, ValueError:
            return  # 读写失败与取消都在下方按实际进度收尾。
        finally:
            # 资格检查等意外失败也要唤醒派单协程，不能一直等到总期限。
            if not self.done.is_set() and self.position != self.raw.file_size_bytes:
                self.abort("interrupted")
            self._close_pipe()  # EOF 先于处理器的 complete 回执。

    async def transfer(self, stream: IO[bytes]) -> None:
        result = await self.link.call(
            self.binding,
            "start",
            self.start_arguments(),
            target=self.target,
        )
        if set(result) != {"accepted"} or result["accepted"] is not True:
            raise Rejected("invalid-result")
        self.started.set()

        server = asyncio.create_task(self.deliver(stream))
        try:
            # 绑定失效由 ProcessorRuntime 取消通道。空闲时不轮询或访问数据库。
            async with asyncio.timeout(max(0, self.deadline - time.monotonic())):
                await self.done.wait()
        except TimeoutError:
            self.abort("interrupted")
            raise Rejected("interrupted") from None
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)
            self._close_pipe()
