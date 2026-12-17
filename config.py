import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class ServerConfig(BaseModel):
    """HTTP 服务配置。"""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8001, ge=1, le=65535)


class Config(BaseModel):
    """Ear 服务端配置。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    server: ServerConfig = Field(default_factory=ServerConfig)


def load_config(path: Path) -> Config:
    """读取并校验 TOML 配置文件。"""
    with path.open("rb") as file:
        return Config.model_validate(tomllib.load(file))
