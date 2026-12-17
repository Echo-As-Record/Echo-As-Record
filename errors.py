from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

PROBLEM_TYPE_PREFIX = "https://example.com/problems/"


@dataclass(frozen=True)
class ErrorDefinition:
    """同一类错误共享的固定定义。"""

    name: str
    title: str
    status: int

    @property
    def type_uri(self) -> str:
        return PROBLEM_TYPE_PREFIX + self.name


class ApiError(Exception):
    """一次预期的业务错误。detail 只填写可公开的说明。"""

    def __init__(self, definition: ErrorDefinition, detail: str | None = None) -> None:
        super().__init__(definition.title)
        self.definition = definition
        self.detail = detail


class Problem(BaseModel):
    """按 RFC 9457 返回给客户端的错误信息。"""

    type: str = Field(description="错误类型的完整 URI")
    title: str = Field(description="错误类型的中文短标题")
    status: int = Field(description="HTTP 状态码")
    detail: str | None = Field(default=None, description="本次错误的具体说明")


def register_error_handlers(app: FastAPI) -> None:
    """为指定的 FastAPI 应用注册错误处理器。"""

    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        definition = exc.definition
        problem = Problem(
            type=definition.type_uri,
            title=definition.title,
            status=definition.status,
            detail=exc.detail,
        )
        return JSONResponse(
            status_code=problem.status,
            content=problem.model_dump(exclude_none=True),
            media_type="application/problem+json",
        )
