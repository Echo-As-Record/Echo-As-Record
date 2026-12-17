import argparse
from pathlib import Path
from typing import Literal
from uuid import UUID

import uvicorn
from pydantic import UUID7, BaseModel, Field

from config import load_config
from errors import EarAPI, problem_responses, register_error_handlers

MOCK_INSTANCE_ID = UUID("019f24f4-3000-7c9d-8cfe-0c28ea8fbc24")

app = EarAPI(
    responses=problem_responses(),
    title="Ear 服务端 API",
    description="Ear 服务端接口",
    version="0.1.0",
)
register_error_handlers(app)


class InfoResponse(BaseModel):
    """客户端在认证前读取的服务信息。"""

    instance_id: UUID7 = Field(
        description="实例标识。当前所有 Mock 部署共用占位值，无法区分实例。",
        examples=[str(MOCK_INSTANCE_ID)],
    )
    server_version: str = Field(
        description="服务端软件版本，不用于协议协商。", examples=[app.version]
    )
    api_versions: list[str] = Field(
        description="支持的协议版本，顺序无关。客户端按自身偏好精确匹配。",
        examples=[["dev0-1"]],
    )
    mode: Literal["mock", "normal"] = Field(
        description="实例运行模式。mock 仅用于合成数据联调，normal 遵守真实业务契约。",
        examples=["mock"],
    )


@app.get(
    "/info",
    tags=["核心"],
    summary="获取服务信息",
    response_description="当前实例、软件版本、协议版本和运行模式",
)
def info() -> InfoResponse:
    """
    无需认证，可安全重试。当前仅模拟 dev0-1 版本协商，尚未开放业务接口。
    无共同版本时暂停业务请求，保留本地数据和待上传任务。
    """
    return InfoResponse(
        instance_id=MOCK_INSTANCE_ID,
        server_version=app.version,
        api_versions=["dev0-1"],
        mode="mock",
    )


class HealthResponse(BaseModel):
    """
    健康检查响应。
    """

    status: Literal["ok"] = Field(description="服务端状态。")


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
