import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError


class ServerConfig(BaseModel):
    """HTTP 服务配置。"""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, str_strip_whitespace=True
    )

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8001, ge=1, le=65535)
    legacy_data_api: bool = False


class AuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    registration_enabled: bool = False
    session_days: int = Field(default=90, ge=1, le=3650)


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    dsn: SecretStr = Field(min_length=1)
    directory: str = Field(min_length=1)
    max_upload_bytes: int = Field(default=512 * 1024 * 1024, strict=True, ge=1)


class Config(BaseModel):
    """Eupho 服务端配置。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    server: ServerConfig = Field(default_factory=ServerConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    storage: StorageConfig | None = None


def describe_config_errors(exc: ValidationError) -> str:
    """只显示模型声明的路径和约束，不输出配置值、未知键或原始异常消息。"""
    sections = {"server": ServerConfig, "auth": AuthConfig, "storage": StorageConfig}
    messages = {
        "missing": "缺少必填配置项",
        "extra_forbidden": "存在未识别的配置项，请检查名称",
        "model_type": "必须是 TOML 表",
        "bool_type": "必须是布尔值（true 或 false）",
        "int_type": "必须是整数",
        "string_type": "必须是字符串",
        "string_too_short": "字符串不能为空",
        "too_short": "不能为空",
    }
    lines: list[str] = []
    for error in exc.errors(include_input=False, include_url=False):
        loc = error["loc"]
        name = "顶层"
        if loc and isinstance(loc[0], str) and loc[0] in sections:
            name = loc[0]
            if len(loc) > 1 and loc[1] in sections[name].model_fields:
                name += f".{loc[1]}"

        kind = error["type"]
        context = error.get("ctx", {})
        message = messages.get(kind, "配置值不合法")
        if kind == "greater_than_equal" and isinstance(context.get("ge"), int):
            message = f"必须大于或等于 {context['ge']}"
        elif kind == "less_than_equal" and isinstance(context.get("le"), int):
            message = f"必须小于或等于 {context['le']}"
        lines.append(f"- {name}：{message}")
    return "\n".join(lines)


def load_config(path: Path) -> Config:
    """读取并校验 TOML 配置文件。"""
    with path.open("rb") as file:
        return Config.model_validate(tomllib.load(file))
