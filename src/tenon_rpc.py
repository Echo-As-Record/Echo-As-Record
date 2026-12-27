"""Eupho 的路由选择、结果形状和公开错误。传输、发现与进程生命周期由 Tenon SDK 负责。"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, cast

from tenon_sdk import LIMIT, Frame, Handler, RpcError, ServiceError, Session, encode

__all__ = ["LIMIT", "Frame", "Link", "Rejected", "connect", "encode"]

_KINDS = {
    "invalid-input",
    "input-too-large",
    "source-unavailable",
    "invalid-result",
    "interrupted",
    "generation-running",
    "revision-conflict",
    "request-conflict",
    "not-found",
    "permission-denied",
    "overloaded",
    "service-unavailable",
}


class Rejected(ServiceError):
    def __init__(self, kind: str = "processor-unavailable") -> None:
        super().__init__(kind)


class Link(Session):
    def __init__(
        self,
        reader: asyncio.StreamReader,
        dependency: str | None = None,
        provider: str | None = None,
    ):
        super().__init__(reader, busy_type="overloaded")
        self.dependency = dependency
        self.provider = provider
        self.binding: str | None = None
        self._listeners: set[Callable[[], None]] = set()

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        """同步记录每一次失效，不能仅靠可合并的 changed 事件观察中间状态。"""
        self._listeners.add(callback)
        return lambda: self._listeners.discard(callback)

    def refresh(self, update: Frame) -> None:
        super().refresh(update)
        for listener in tuple(self._listeners):
            listener()
        if self.dependency and self.provider:
            self.binding = self.select(self.dependency, self.provider, "1.0")

    async def request(self, method: str, params: Frame, timeout: float = 5) -> Frame:
        try:
            result = await super().request(method, params, timeout)
        except RpcError as exc:
            if exc.code == -32004 or self.stopping.is_set():
                raise Rejected("interrupted") from None
            if exc.code == -32020 and exc.kind in _KINDS:
                raise Rejected(exc.kind) from None
            raise Rejected() from None
        if not isinstance(result, dict):
            raise Rejected("invalid-result")
        return cast(Frame, result)

    async def call(
        self,
        binding: str,
        method: str,
        arguments: Frame,
        *,
        parent: int | None = None,
        target: tuple[str, str, str] | None = None,
        timeout_ms: int = 10000,
    ) -> Frame:
        if binding != (self.binding if target is None else self.select(*target)):
            raise Rejected()
        try:
            return await super().call(
                binding, method, arguments, parent=parent, timeout_ms=timeout_ms
            )
        except RpcError:
            raise Rejected() from None

    async def run(
        self,
        module: str,
        version: str,
        start: Callable[[Frame], Awaitable[None]],
        handler: Handler,
        work: Callable[[], Coroutine[Any, Any, object]] | None = None,
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        async def initialize(config: Frame) -> None:
            if self.dependency is not None and self.snapshot(self.dependency) is None:
                raise ValueError("missing declared dependency")
            await start(config)

        async def invoke(i: int, params: Frame) -> Frame:
            try:
                return await handler(i, params)
            except KeyError, ValueError, TypeError, RecursionError:
                raise Rejected("invalid-result") from None

        await super().run(module, version, initialize, invoke, work, close)


async def connect(dependency: str | None = None, provider: str | None = None) -> Link:
    return await Link.stdio(dependency=dependency, provider=provider)
