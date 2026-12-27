from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class ServerConfig(BaseModel):
    """HTTP 服务配置。"""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, str_strip_whitespace=True
    )

    host: Literal["127.0.0.1"] = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    legacy_data_api: bool = False


class AuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    registration_enabled: bool = False
    session_days: int = Field(default=90, ge=1, le=3650)


class StorageConfig(BaseModel):
    """仅在模块内部构造的存储连接参数，不接受管理员指定路径。"""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    dsn: SecretStr = Field(min_length=1)
    directory: str = Field(min_length=1)


class InitialAdmin(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )
    username: str
    password: SecretStr = Field(repr=False)


class Config(BaseModel):
    """Tenon 交付的静态配置；已有数据时不再解析引导凭据。"""

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, hide_input_in_errors=True
    )
    server: ServerConfig = Field(default_factory=ServerConfig)
    initial_admin: InitialAdmin | None = Field(default=None, repr=False)

    @classmethod
    def for_start(cls, settings: dict[str, object], *, fresh: bool) -> Config:
        values = settings.copy()
        if not fresh:
            values.pop("initial_admin", None)
        try:
            config = cls.model_validate(values)
        except ValueError:
            raise ValueError(
                "Core 静态配置无效，请核对 server 和 initial_admin"
            ) from None
        if fresh and config.initial_admin is None:
            raise ValueError("首次启动必须配置 initial_admin")
        return config
