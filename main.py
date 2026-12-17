import argparse
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel, Field

from config import load_config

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


def main(argv: list[str] | None = None) -> None:
    """读取实例配置并启动 HTTP 服务。"""
    parser = argparse.ArgumentParser(description="启动 Ear 服务端")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.toml"),
        help="配置文件路径（默认：当前目录下的 config.toml）",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except FileNotFoundError:
        parser.error(
            f"找不到配置文件 {args.config}，请复制 config.example.toml 或用 --config 指定路径"
        )
    except (OSError, ValueError) as error:
        parser.error(f"无法加载配置文件 {args.config}：{error}")

    uvicorn.run(app, host=config.server.host, port=config.server.port)


if __name__ == "__main__":
    main()
