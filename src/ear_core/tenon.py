"""以普通 Tenon 模块运行 Ear HTTP 和持久任务消费，不给处理器数据库或文件路径。"""

import asyncio
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import uvicorn

from src.tenon_rpc import Frame, Link, Rejected, connect

from .common import SERVER_VERSION
from .config import load_config
from .database import Database, open_database
from .gateway.calls import Gateway
from .http.errors import ApiError
from .processing.stream import StreamLane
from .processing.tasks import CONVERSATION, PROCESSORS, SPEECH, Processor
from .processing.worker import (
    Claim,
    authorized_source,
    claim_next,
    fail_claim,
    finish,
    recover_expired,
)
from .raw_data.storage import verified_file
from .server import create_app

# 只承载小型 UTF-8 对话。预留 JSON 字符转义和宿主转发信封空间。
MAX_TEXT = 128 * 1024


@dataclass
class Ticket:
    claim: Claim
    binding: str
    nonce: str
    used: bool = False
    delivered: bool = False


def _read(db: Database, claim: Claim) -> str:
    try:
        raw = authorized_source(db, claim)
        if raw is None or not CONVERSATION.matches(raw):
            raise Rejected("source-unavailable")
        if raw.file_size_bytes > MAX_TEXT:
            raise Rejected("input-too-large")
        with verified_file(db, raw) as stream:
            return stream.read(MAX_TEXT + 1).decode("utf-8")
    except UnicodeDecodeError:
        raise Rejected("invalid-input") from None
    except OSError, ApiError, ValueError:
        raise Rejected("source-unavailable") from None


class Core:
    def __init__(self, link: Link) -> None:
        self.link = link
        self.ticket: Ticket | None = None
        self.speech: StreamLane
        self.db: Database
        self.server: uvicorn.Server
        self.http: asyncio.Task[None] | None = None

    async def start(self, settings: Frame) -> None:
        if set(settings) != {"config_path"}:
            raise ValueError("expected config_path only")
        path = Path(settings["config_path"])
        if not path.is_absolute():
            raise ValueError("expected absolute path")
        config = load_config(path)
        if config.storage is None or config.server.host != "127.0.0.1":
            raise ValueError("only loopback with initialized storage is supported")
        self.db = await asyncio.to_thread(
            open_database, config.storage, path.resolve().parent
        )
        self.gateway = Gateway(self.db, self.link)
        self.speech = StreamLane(self.db, self.link)
        self.server = uvicorn.Server(
            uvicorn.Config(
                create_app(self.db, config.auth, self.gateway),
                host=config.server.host,
                port=config.server.port,
                access_log=False,
                proxy_headers=False,
                log_config=None,
                timeout_graceful_shutdown=3,
            )
        )
        self.http = asyncio.create_task(self.server.serve())
        async with asyncio.timeout(15):
            while not self.server.started:
                if self.http.done() or self.link.stopping.is_set():
                    raise ConnectionError("HTTP startup failed")
                await asyncio.sleep(0.01)

    async def read(self, _i: int, params: Frame) -> Frame:
        if params.get("service") == "ear.context":
            return await self.gateway.resolve(params)
        if params.get("service") == SPEECH.stream_service:
            return await self.speech.invoke(params)
        ticket = self.ticket
        args = params["arguments"]
        if (
            not ticket
            or ticket.used
            or self.link.stopping.is_set()
            or ticket.binding != self.link.binding
            or params["service"] != "ear.processing"
            or params["version"] != "1.0"
            or params["method"] != "read"
            or params["caller"]["module"] != ticket.claim.task.processor
            or not params["caller"]["instance"]
            or set(args) != {"ticket"}
            or args["ticket"] != ticket.nonce
        ):
            raise Rejected("source-unavailable")
        ticket.used = True
        text = await asyncio.to_thread(_read, self.db, ticket.claim)
        if (
            self.ticket is not ticket
            or self.link.binding != ticket.binding
            or self.link.stopping.is_set()
        ):
            raise Rejected("source-unavailable")
        ticket.delivered = True
        return {"text": text}

    async def dispatch(self, claim: Claim, binding: str) -> None:
        ticket = Ticket(claim, binding, secrets.token_urlsafe(32))
        self.ticket = ticket
        try:
            if (
                claim.task.processor_version != CONVERSATION.version
                or claim.task.processor != CONVERSATION.id
            ):
                raise Rejected()
            result = await self.link.call(binding, "process", {"ticket": ticket.nonce})
            if (
                not ticket.delivered
                or set(result) != {"records"}
                or not isinstance(result["records"], list)
            ):
                raise Rejected("invalid-result")
            rows = cast(list[dict[str, object]], result["records"])

            def current() -> bool:
                return (
                    self.ticket is ticket
                    and self.link.binding == binding
                    and not self.link.stopping.is_set()
                )

            if not await asyncio.to_thread(finish, self.db, claim, rows, current):
                raise Rejected("interrupted")
        except Rejected as exc:
            await asyncio.to_thread(fail_claim, self.db, claim, exc.kind)
        except ValueError, TypeError, RecursionError, LookupError:
            await asyncio.to_thread(fail_claim, self.db, claim, "invalid-result")
        finally:
            self.ticket = None

    async def _lane(self, processor: Processor) -> None:
        # 一个受信适配器一个槽；只在其准确目标有授权绑定时领取。
        while not self.link.stopping.is_set():
            binding = self.link.select(processor.service, processor.id, "1.0")
            if binding is not None:
                claim = await asyncio.to_thread(claim_next, self.db, processor.id)
                if claim is not None:
                    if processor == CONVERSATION:
                        await self.dispatch(claim, binding)
                    elif processor == SPEECH:
                        await self.speech.dispatch(claim, binding)
                    continue
            await asyncio.sleep(0.5)

    async def _recover(self) -> None:
        while not self.link.stopping.is_set():
            await asyncio.to_thread(recover_expired, self.db)
            await asyncio.sleep(5)

    async def work(self) -> None:
        assert self.http is not None
        tasks = [asyncio.create_task(self._lane(item)) for item in PROCESSORS.values()]
        tasks.append(asyncio.create_task(self._recover()))
        try:
            done, _ = await asyncio.wait(
                [*tasks, self.http], return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        if self.http is not None:
            self.server.should_exit = True
            await self.http


async def main() -> None:
    link = await connect("demo.processor", CONVERSATION.id)
    core = Core(link)
    await link.run(
        "ear.core.main", SERVER_VERSION, core.start, core.read, core.work, core.close
    )


if __name__ == "__main__":
    asyncio.run(main())
