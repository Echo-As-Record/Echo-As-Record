"""读请求体前关闭未配置的业务入口；读流时也计数，不依赖 Content-Length。"""

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..auth import STORAGE_NOT_CONFIGURED
from ..common import API_PREFIX
from .errors import BAD_REQUEST, CONTENT_TOO_LARGE, problem_response


class RequestLimits:
    def __init__(
        self, app: ASGIApp, upload_limit: int | None, *, prefix: str = API_PREFIX
    ) -> None:
        self.prefix = prefix
        self.app = app
        self.upload_limit = upload_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(f"{self.prefix}/"):
            await self.app(scope, receive, send)
            return
        if self.upload_limit is None:
            await problem_response(STORAGE_NOT_CONFIGURED)(scope, receive, send)
            return

        # multipart 除原始文件外还需要容纳采集字段和分隔符。
        limit = 16 * 1024
        if scope["method"] == "PUT" and scope["path"].startswith(
            f"{self.prefix}/raw-data/"
        ):
            limit = self.upload_limit + 128 * 1024
        elif scope["method"] == "PATCH" and scope["path"].startswith(
            f"{self.prefix}/records/"
        ):
            limit = 512 * 1024
        elif scope["method"] == "POST" and scope["path"] == f"{self.prefix}/app-calls":
            limit = 256 * 1024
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
