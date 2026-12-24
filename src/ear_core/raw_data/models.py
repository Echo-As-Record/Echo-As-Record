from pathlib import PureWindowsPath
from typing import Annotated, Self
from zoneinfo import available_timezones

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from ..common import Identifier, Timestamp, UserID

_SNAKE = r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
# RFC 6838 restricted-name；采集声明只接受小写，不接受参数和通配符。
_MEDIA_NAME = r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}"
_TIMEZONES = available_timezones() - {"localtime", "posixrules"}

MediaType = Annotated[str, Field(pattern=rf"^{_MEDIA_NAME}/{_MEDIA_NAME}$")]
DataType = Annotated[str, Field(max_length=64, pattern=rf"^{_SNAKE}$")]
FormatName = Annotated[
    str, Field(max_length=255, pattern=rf"^{_SNAKE}\.{_SNAKE}\.v(0|[1-9][0-9]*)$")
]
FileSize = Annotated[
    int, Field(strict=True, ge=0, le=2**63 - 1, description="原始文件字节数")
]
Sha256 = Annotated[
    str, Field(pattern=r"^[0-9a-f]{64}$", description="原始文件全部字节的 SHA-256")
]


def valid_timezone(value: str | None) -> str | None:
    if value is not None and value not in _TIMEZONES:
        raise PydanticCustomError("timezone_invalid", "必须是 IANA 时区名")
    return value


class Capture(BaseModel):
    """采集端提供的不可变字段。所有字段必填，未知的可空字段显式传 null。"""

    model_config = ConfigDict(extra="forbid")

    id: Identifier = Field(description="采集端生成的原始数据 ID")
    type: DataType = Field(description="业务类型，如 audio、imu")
    source_type: DataType | None = Field(description="来源类别，如 smart_ring")
    source_id: Identifier | None = Field(
        description="来源实例 ID，有值时须提供来源类别"
    )
    capture_device_id: Identifier = Field(description="首次采集或导入的客户端安装 ID")
    started_at: Timestamp = Field(description="事件时刻或时间段起点（含）")
    ended_at: Timestamp | None = Field(
        description="晚于起点的终点（不含）；null 表示瞬时事件"
    )
    timezone: str | None = Field(max_length=255, description="事件发生时的 IANA 时区名")
    file_name: str | None = Field(
        min_length=1,
        max_length=255,
        pattern=r"^[^/\\\x00-\x1f\x7f-\x9f]+$",
        description="原始文件名，不含目录、盘符或控制字符",
    )
    media_type: MediaType | None = Field(
        description="采集端声明的小写 type/subtype，不含参数",
    )
    format: FormatName | None = Field(
        description="命名空间.格式名称.v主版本号，如 earrecorder.imu.v1",
    )
    file_size_bytes: FileSize
    sha256: Sha256
    capture_note: str | None = Field(
        max_length=4096,
        pattern=r"^[^\x00]*$",
        description="采集或首次导入时的纯文本说明，允许换行",
    )

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value: str | None) -> str | None:
        # 只校验新输入。时区库升级后仍须能读出此前接受的名称。
        return valid_timezone(value) if cls is Capture else value

    @field_validator("file_name")
    @classmethod
    def check_file_name(cls, value: str | None) -> str | None:
        if value is not None and (
            not value.strip() or value in (".", "..") or PureWindowsPath(value).drive
        ):
            raise PydanticCustomError("file_name_invalid", "必须是单个文件名")
        return value

    @model_validator(mode="after")
    def check_capture(self) -> Self:
        if self.source_id is not None and self.source_type is None:
            raise PydanticCustomError(
                "source_type_required", "有来源 ID 时必须提供来源类别"
            )
        if self.ended_at is not None and self.ended_at <= self.started_at:
            raise PydanticCustomError("event_end_invalid", "结束时间必须晚于开始时间")
        return self


class RawData(Capture):
    user_id: UserID = Field(description="当前实例内的用户 ID")
    uploaded_at: Timestamp = Field(description="当前副本首次成功保存的时间")


class Receipt(BaseModel):
    id: Identifier = Field(description="原始数据 ID")
    file_size_bytes: FileSize
    sha256: Sha256
    uploaded_at: Timestamp = Field(description="当前副本首次成功保存的时间")


class RawPage(BaseModel):
    items: list[RawData] = Field(description="本页的原始数据元信息")
    next_cursor: str | None = Field(description="下一页游标；null 表示已到末页")
