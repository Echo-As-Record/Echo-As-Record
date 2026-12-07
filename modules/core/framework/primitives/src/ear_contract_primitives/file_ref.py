"""Common wire reference to a captured file."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FileRef(BaseModel):
    """大文件引用：相对 Octopus 数据根目录的路径、SHA-256、字节数。"""

    model_config = ConfigDict(frozen=True, extra="allow")
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)

    @field_validator("path")
    @classmethod
    def _relative_path(cls, value: str) -> str:
        if value.startswith("/") or ".." in value.split("/"):
            raise ValueError("path 必须是相对路径，且不能含 .. 段")
        return value
