"""读请求体前关闭未配置的业务入口；读流时也计数，不依赖 Content-Length。"""

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..admin_settings import read_settings
from ..auth import STORAGE_NOT_CONFIGURED
from ..common import API_PREFIX
from ..database import Database
from ..gateway.transfer import MAX_BLOB, MAX_METADATA
from .errors import BAD_REQUEST, CONTENT_TOO_LARGE, problem_response


class RequestLimits:
    def __init__(
        self, app: ASGIApp, db: Database | None, *, prefix: str = API_PREFIX
    ) -> None:
        self.prefix = prefix
        self.app = app
        self.db = db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(f"{self.prefix}/"):
            await self.app(scope, receive, send)
            return
        if self.db is None:
            await problem_response(STORAGE_NOT_CONFIGURED)(scope, receive, send)
            return

        limit = 16 * 1024
        upload = scope["method"] == "PUT" and scope["path"].startswith(
            f"{self.prefix}/raw-data/"
        )
        if upload or (
            scope["method"] == "POST"
            and scope["path"]
            in (f"{self.prefix}/auth/register", f"{self.prefix}/auth/login")
        ):
            # 只在受影响的入口读一次。读取请求体、密码校验和落盘期间均不持有数据库事务。
            settings = await run_in_threadpool(read_settings, self.db)
            scope.setdefault("state", {})["admin_settings"] = settings
            if upload:
                # multipart 除原始文件外还需要容纳采集字段和分隔符。
                limit = settings.max_upload_bytes + 128 * 1024
        elif scope["method"] == "PATCH" and scope["path"].startswith(
            f"{self.prefix}/records/"
        ):
            limit = 512 * 1024
        elif (
            scope["method"] == "POST"
            and scope["path"] == f"{API_PREFIX}/processing/batch"
        ):
            # 一份确认清单最多含 100 个独立请求。
            limit = 64 * 1024
        elif scope["method"] == "POST" and scope["path"] == f"{self.prefix}/app-calls":
            limit = MAX_METADATA
            if (
                Headers(scope=scope)
                .get("content-type", "")
                .partition(";")[0]
                .strip()
                .lower()
                == "multipart/form-data"
            ):
                limit += MAX_BLOB + 16 * 1024
        length = Headers(scope=scope).get("content-length")
        if length is not None:
            if not length.isdecimal() or len(length) > 20:
                await problem_response(BAD_REQUEST)(scope, receive, send)
                return
            if int(length) > limit:
                await problem_response(CONTENT_TOO_LARGE)(scope, receive, send)
                return

        async def limited_receive() -> Message:
            nonlocal limit
            message = await receive()
            limit -= len(message.get("body", b""))
            if limit < 0:
                raise HTTPException(413)
            return message

        async def private_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "private, no-store"
            await send(message)

        await self.app(scope, limited_receive, private_send)
