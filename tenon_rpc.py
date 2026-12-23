"""Tenon 1.0 开发适配器。只消费一个已声明的服务；不是宿主或通用 SDK。"""

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any

Frame = dict[str, Any]
Handler = Callable[[int, Frame], Awaitable[Frame]]
LIMIT = 1024 * 1024
MAX_ID = 2**53 - 1


class Rejected(Exception):
    """仅携带安全的错误分类，不把未受信任的远端消息写入日志或任务。"""

    def __init__(self, kind: str = "processor-unavailable") -> None:
        self.kind = kind
        super().__init__(kind)


def encode(frame: Frame) -> bytes:
    data = (
        json.dumps(
            {"jsonrpc": "2.0", **frame},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )
    if len(data) > LIMIT:
        raise ValueError("oversized RPC frame")
    return data


def _unique(pairs: list[tuple[str, Any]]) -> Frame:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate key")
    return value


def _invalid_number(_: str) -> None:
    raise ValueError("invalid number")


class Link:
    def __init__(self, reader: asyncio.StreamReader, dependency: str, provider: str):
        self.reader = reader
        self.dependency = dependency
        self.provider = provider
        self.revision = 0
        self.binding: str | None = None
        self.changed = asyncio.Event()
        self.stopping = asyncio.Event()
        self.shutdown_id: int | None = None
        self.pending: dict[int, asyncio.Future[Frame]] = {}
        self.active: dict[int, asyncio.Task[None]] = {}
        self.next_id = 1
        self.last_host_id = 0
        self.lock = asyncio.Lock()

    def refresh(self, snapshot: Frame) -> None:
        if (
            snapshot["service"] != self.dependency
            or type(snapshot["revision"]) is not int
        ):
            raise ValueError("unexpected dependency")
        if snapshot["revision"] <= self.revision:
            return
        # 不按顺序选择同名服务，不把旧实例的工作转交给另一个提供者。
        choices = [
            b["id"]
            for b in snapshot["bindings"]
            if b["provider"] == self.provider and b["version"] == "1.0"
        ]
        if len(choices) > 1 or any(not isinstance(k, str) or not k for k in choices):
            raise ValueError("ambiguous binding")
        self.binding = choices[0] if choices else None
        self.revision = snapshot["revision"]
        self.changed.set()

    async def read(self) -> Frame:
        line = await self.reader.readuntil(b"\n")
        if len(line) > LIMIT or b"\r" in line:
            raise ValueError("invalid frame")
        frame: Frame = json.loads(
            line.decode("utf-8"),
            object_pairs_hook=_unique,
            parse_constant=_invalid_number,
        )
        if (
            frame["jsonrpc"] != "2.0"
            or sum(k in frame for k in ("method", "result", "error")) != 1
        ):
            raise ValueError("invalid RPC envelope")
        if "id" in frame:
            i = frame["id"]
            if type(i) is not int or not 1 <= i <= MAX_ID:
                raise ValueError("invalid ID")
            if "method" in frame:
                if i <= self.last_host_id:
                    raise ValueError("out of order request")
                self.last_host_id = i
        return frame

    async def send(self, frame: Frame) -> None:
        data = encode(frame)
        async with self.lock:
            # 所有写入通过同一缓冲流；读循环始终能处理反向调用。
            writing = asyncio.create_task(asyncio.to_thread(_write, data))
            try:
                await asyncio.shield(writing)
            except asyncio.CancelledError:
                await writing
                raise

    async def request(self, method: str, params: Frame, timeout: float = 5) -> Frame:
        if self.stopping.is_set() or self.next_id > MAX_ID:
            raise Rejected()
        i = self.next_id
        self.next_id += 1
        reply = asyncio.get_running_loop().create_future()
        self.pending[i] = reply
        try:
            async with asyncio.timeout(timeout):
                await self.send({"id": i, "method": method, "params": params})
                response = await reply
        except TimeoutError:
            await self.send({"method": "tenon.cancel", "params": {"id": i}})
            raise Rejected("interrupted") from None
        finally:
            self.pending.pop(i, None)
        if "error" in response:
            error = response["error"]
            kind = error.get("data", {}).get("type")
            if error.get("code") == -32020 and kind in (
                "invalid-input",
                "input-too-large",
                "source-unavailable",
                "invalid-result",
                "interrupted",
            ):
                raise Rejected(kind)
            raise Rejected()
        if not isinstance(response["result"], dict):
            raise Rejected("invalid-result")
        return response["result"]

    async def call(
        self, binding: str, method: str, arguments: Frame, *, parent: int | None = None
    ) -> Frame:
        if binding != self.binding:
            raise Rejected()
        params: Frame = {
            "binding": binding,
            "method": method,
            "arguments": arguments,
            "timeout_ms": 10000,
        }
        if parent is not None:
            params["parent_id"] = parent
        return await self.request("tenon.call", params, 11)

    async def respond(self, i: int, params: Frame, handler: Handler) -> None:
        try:
            result = await handler(i, params)
            await self.send({"id": i, "result": result})
        except Rejected as exc:
            await self.send(_error(i, exc.kind))
        except KeyError, ValueError, TypeError, RecursionError:
            await self.send(_error(i, "invalid-result"))

    def _completed(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.stopping.set()

    async def pump(self, handler: Handler) -> None:
        try:
            while not self.stopping.is_set():
                v = await self.read()
                method = v.get("method")
                if method is None:
                    waiter = self.pending.get(v["id"])
                    if waiter and not waiter.done():
                        waiter.set_result(v)
                elif method == "tenon.services_changed" and "id" not in v:
                    self.refresh(v["params"])
                elif method == "tenon.shutdown":
                    self.shutdown_id = v["id"]
                    return
                elif method == "tenon.cancel" and "id" not in v:
                    job = self.active.get(v["params"]["id"])
                    if job:
                        job.cancel()
                elif method == "tenon.invoke":
                    i = v["id"]
                    if self.active:
                        await self.send(_error(i, "overloaded"))
                        continue
                    job = asyncio.create_task(self.respond(i, v["params"], handler))
                    self.active[i] = job
                    job.add_done_callback(self._completed)
                    job.add_done_callback(lambda _, key=i: self.active.pop(key, None))
                elif "id" in v:
                    await self.send(
                        {
                            "id": v["id"],
                            "error": {"code": -32601, "message": "method_not_found"},
                        }
                    )
        finally:
            self.stopping.set()
            for waiter in self.pending.values():
                if not waiter.done():
                    waiter.set_exception(Rejected("interrupted"))

    async def run(
        self,
        module: str,
        version: str,
        start: Callable[[Frame], Awaitable[None]],
        handler: Handler,
        work: Callable[[], Coroutine[Any, Any, object]],
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        init = await self.read()
        params = init["params"]
        if (
            init.get("method") != "tenon.initialize"
            or params["protocol"] != "1.0"
            or params["module"] != {"id": module, "version": version}
        ):
            raise ValueError("unexpected initialization")
        (snapshot,) = params["dependencies"]
        self.refresh(snapshot)
        await self.send({"id": init["id"], "result": {}})
        reader = asyncio.create_task(self.pump(handler))
        jobs: list[asyncio.Task[object]] = [reader]
        try:
            await start(params["config"])
            await self.request("tenon.ready", {})
            jobs.extend(
                [asyncio.create_task(work()), asyncio.create_task(self.stopping.wait())]
            )
            await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.stopping.set()
            jobs.extend(self.active.values())
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if close is not None:
                await close()
        if self.shutdown_id is None:
            raise ConnectionError("Tenon session ended")
        await self.send({"id": self.shutdown_id, "result": {}})


def _write(data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        written = sys.stdout.buffer.write(remaining)
        if not written:
            raise BrokenPipeError
        remaining = remaining[written:]
    sys.stdout.buffer.flush()


def _error(i: int, kind: str) -> Frame:
    return {
        "id": i,
        "error": {
            "code": -32020,
            "message": "request rejected",
            "data": {"type": kind},
        },
    }


async def connect(dependency: str, provider: str) -> Link:
    reader = asyncio.StreamReader(limit=LIMIT)
    await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer
    )
    return Link(reader, dependency, provider)
