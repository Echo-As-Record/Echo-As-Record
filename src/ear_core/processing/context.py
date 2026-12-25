"""单次、单原件的处理任务上下文。大块字节走一次性本地窗口，控制调用走 Tenon。"""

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
from pathlib import Path
from typing import IO, cast

from src.tenon_rpc import Frame, Link, Rejected

from ..database import Database
from ..http.errors import ApiError
from ..raw_data.models import RawData
from ..raw_data.storage import verified_file
from .registry import TASK_SERVICE, Processor
from .staging import Candidates, Rows
from .worker import (
    Claim,
    ClaimedTask,
    authorized_source,
    fail_claim,
    finish,
    renew,
    task_authorized,
    validate_block,
)

WINDOW = 1024 * 1024
WINDOW_TTL = 5.0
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


async def blocking[T](fn: Callable[[], T]) -> T:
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


class Transfer[T: ClaimedTask]:
    service = TASK_SERVICE
    prefix = "ear-task-"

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
        self.fields = processor.spec.context_fields or []
        self.verified = False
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
        self.can_stage = processor.spec.task_protocol == "1.1"
        self.staged: Candidates | None = None
        self.rows: Rows | Candidates | None = None
        self.endpoint = self.prefix + secrets.token_hex(16)

    def current(self) -> bool:
        now = time.monotonic()
        return (
            not self.closed
            and not self.link.stopping.is_set()
            and self.link.select(*self.target) == self.binding
            and now < self.deadline
            and (self.window is None or now < self.window.deadline)
        )

    def authorized(self, proof: str | None) -> bool:
        raise NotImplementedError

    def supports(self, version: str) -> bool:
        raise NotImplementedError

    def validate_rows(self, rows: Rows) -> int:
        raise NotImplementedError

    def rejection(self, args: Frame) -> Frame:
        raise Rejected()

    async def check(self, proof: str | None = None) -> None:
        if (
            not self.current()
            or not await asyncio.to_thread(self.authorized, proof)
            or not self.current()
        ):
            raise Rejected("source-unavailable")

    async def heartbeat(self) -> bool:
        raise NotImplementedError

    async def accept(self, args: Frame, instance: str) -> Frame:
        raise NotImplementedError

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

    async def invoke(self, params: Frame) -> Frame:
        caller = params["caller"]
        instance = caller["instance"]
        args = params["arguments"]
        method = params["method"]
        if (
            params["service"] != self.service
            or not self.supports(params["version"])
            or caller["module"] != self.target[1]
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
                if (
                    not self.current()
                    or self.done.is_set()
                    or self.instance is not None
                    or args.get("ticket") != self.ticket
                ):
                    raise Rejected()
                fields = await self.accept(args, instance)
                self.instance = instance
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
                if not await self.heartbeat() or not self.current():
                    raise Rejected("interrupted")
                return {}
            await self.check()
            if method == "check" and set(args) == {"handle"}:
                return {}
            if (
                method == "verify"
                and set(args) == {"handle", "size", "sha256"}
                and not self.verified
            ):
                if not self.received(args):
                    self.abort("invalid-result")
                    raise Rejected("invalid-result")
                self.verified = True
                return {"verified": True}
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
            if method == "stage" and not self.can_stage:
                raise Rejected()
            if method in ("stage", "complete"):
                try:
                    if method == "stage":
                        return await self._stage(args)
                    self.rows = self.validate(args)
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
            and self.window is None
            and type(args["size"]) is int
            and args["size"] == self.position
            and args["sha256"] == self.raw.sha256
        )

    async def _stage(self, args: Frame) -> Frame:
        if set(args) != {"handle", "index", "records"} or not isinstance(
            args["records"], list
        ):
            raise ValueError("invalid stage request")
        if self.staged is None:
            self.staged = Candidates(
                self.claim.claim_id, Path(self.link.resources["runtime"])
            )
        staged = self.staged
        index = args["index"]
        rows = cast(Rows, args["records"])
        block = await blocking(lambda: staged.append(index, rows, self.validate_rows))
        # 等待磁盘写入期间也可能撤权或换绑。回执不提供新的续租或读取资格。
        await self.check()
        return {"index": index, "count": block.count, "receipt": block.receipt}

    def validate(self, args: Frame) -> Rows | Candidates:
        if not self.received(args):
            raise ValueError
        if self.staged is not None:
            if set(args) != {"handle", "size", "sha256", "chunks", "count", "receipt"}:
                raise ValueError("cannot mix inline and staged results")
            self.staged.seal(args["chunks"], args["count"], args["receipt"])
            return self.staged
        if set(args) != {"handle", "size", "sha256", "records"} or not isinstance(
            args["records"], list
        ):
            raise ValueError("expected inline records")
        return cast(Rows, args["records"])

    async def close(self) -> None:
        # 宿主取消、断连或 RPC 失败时，后台写入仍可能持有文件；等它离开再回收。
        self.closed = True
        self.started.set()
        async with self.lock:
            if self.staged is not None:
                self.staged.close()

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
                    data = await blocking(lambda: stream.read(window.size))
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
                        if self.link.select(*self.target) != self.binding:
                            raise Rejected("processor-unavailable")
                        await self.check()
            finally:
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)


class TaskContext(Transfer[Claim]):
    """仅用于旧版本登记通道。2.0 不从本类继承证明或任何额外字段。"""

    def supports(self, version: str) -> bool:
        return version == "1.1" or (not self.can_stage and version == "1.0")

    def authorized(self, proof: str | None) -> bool:
        return task_authorized(self.db, self.claim, proof)

    async def heartbeat(self) -> bool:
        return await asyncio.to_thread(
            renew, self.db, self.claim, self.current, self.deadline
        )

    def validate_rows(self, rows: Rows) -> int:
        return validate_block(self.db, self.claim, rows)

    async def accept(self, args: Frame, instance: str) -> Frame:
        if (
            set(args) != {"ticket", "proof"}
            or not isinstance(args.get("proof"), str)
            or not re.fullmatch("[a-f0-9]{64}", args["proof"])
        ):
            raise Rejected()
        await self.check(args["proof"])
        fields = self.metadata()
        if "scope" in self.fields:
            fields["scope"] = reuse_scope(self.claim, self.binding, instance)
        if "device_capture" in self.fields:
            fields["device_capture"] = self.raw.source_type in ("phone", "desktop")
        return fields


class TaskLane:
    """同一安装一次运行一件；每次分配都创建新句柄、新窗口和新执行资格。"""

    def __init__(self, db: Database, link: Link, processor: Processor):
        self.db = db
        self.link = link
        self.processor = processor
        self.active: TaskContext | None = None

    def context(self, claim: Claim, binding: str, raw: RawData) -> TaskContext:
        if self.processor.spec.task_protocol is None:
            raise Rejected("processor-unavailable")
        return TaskContext(self.db, self.link, claim, binding, raw, self.processor)

    async def invoke(self, params: Frame) -> Frame:
        if self.active is None:
            raise Rejected()
        return await self.active.invoke(params)

    async def dispatch(self, claim: Claim, binding: str) -> None:
        deadline = time.monotonic() + MAX_ATTEMPT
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
            if raw.file_size_bytes > self.db.max_upload_bytes:
                raise Rejected("input-too-large")
            attempt = self.context(claim, binding, raw)
            attempt.deadline = deadline
            self.active = attempt
            try:
                with ExitStack() as stack:
                    stream = await blocking(
                        lambda: stack.enter_context(verified_file(self.db, raw))
                    )
                    await attempt.check()
                    await attempt.transfer(stream)
                if attempt.failure:
                    raise Rejected(attempt.failure)
                if attempt.rows is None or not attempt.current():
                    raise Rejected("interrupted")
                rows = attempt.rows
                try:
                    published = await blocking(
                        lambda: finish(self.db, claim, rows, attempt.current)
                    )
                except OSError:
                    # 原件已核对并关闭。此时是候选回读失败，不能误报原件损坏。
                    raise Rejected("interrupted") from None
                if not published:
                    raise Rejected("interrupted")
            finally:
                self.active = None
                await attempt.close()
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
        except ValueError, TypeError, RecursionError, LookupError:
            await asyncio.to_thread(fail_claim, self.db, claim, "invalid-result")
        except OSError, ApiError:
            await asyncio.to_thread(fail_claim, self.db, claim, "source-unavailable")
