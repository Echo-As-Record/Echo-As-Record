from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, Field

app = FastAPI(
    title="Ear 服务端 API",
    description="Ear 服务端接口",
    version="0.1.0",
)


class HealthResponse(BaseModel):
    """
    健康检查响应。
    """

    status: Literal["ok"] = Field(description="服务端状态")


@app.get(
    "/health/live",
    tags=["核心"],
    summary="健康检查",
    response_description="服务正常",
)
def live() -> HealthResponse:
    """
    检查服务端是否能够正常响应 HTTP 请求。
    """
    return HealthResponse(status="ok")
