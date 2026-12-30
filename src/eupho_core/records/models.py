"""记录的读模型、用户编辑与时间线筛选。没有面向外部的记录创建请求。"""

from datetime import timedelta
from typing import Annotated, Literal, Self

from pydantic import (
    MISSING,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from ..common import Identifier, Timestamp, UserID
from ..event_query import EventFilter, EventQuery, TimeMatch
from ..raw_data.models import DataType, FormatName, valid_timezone

Evidence = Literal["observed", "computed", "inferred", "user_stated"]
Data = dict[str, JsonValue]
Content = Annotated[str, Field(min_length=1, max_length=65536, pattern=r"^[^\x00]*$")]


class Record(BaseModel):
    id: Identifier = Field(description="记录 ID，独立于原始数据 ID")
    user_id: UserID = Field(description="当前实例内的用户 ID")
    started_at: Timestamp = Field(description="事件时刻或时间段起点（含）")
    ended_at: Timestamp | None = Field(
        description="时间段终点（不含），null 表示瞬时事件"
    )
    timezone: str | None = Field(description="事件发生时的 IANA 时区名，未知时为 null")
    created_at: Timestamp = Field(description="服务端创建记录的时间")
    updated_at: Timestamp = Field(
        description="服务端最后写入本条记录的时间，不是同步位置"
    )
    revision: Identifier = Field(description="本条记录的当前修订，只用于写前相等比较")
    raw_data_id: Identifier = Field(description="来源原始数据 ID，不保证原件仍存在")
    producer: str = Field(description="最初生产记录的模块 ID")
    producer_version: str = Field(description="生产模块当时的版本")
    processing_id: Identifier | None = Field(description="处理批次 ID，基础记录为 null")
    type: DataType = Field(description="开放的业务类型，base 为基础记录")
    evidence: Evidence = Field(
        description="当前内容的信息性质；主动编辑后为 user_stated"
    )
    content: Content = Field(description="可独立阅读的纯文本，最多 64 KiB UTF-8")
    format: FormatName | None = Field(
        description="不可变的结构化记录格式名，纯文本为 null"
    )
    data: Data | None = Field(description="与格式匹配的 JSON 对象，纯文本为 null")


class RecordEdit(BaseModel):
    """省略的字段保持原值。结构化记录只提交完整 data，不同时提交 content。"""

    model_config = ConfigDict(extra="forbid")

    content: Content | MISSING = Field(
        default=MISSING, description="纯文本记录的新正文，非空，UTF-8 最多 64 KiB"
    )
    data: Data | MISSING = Field(
        default=MISSING,
        description="完整替换结构化内容，规范化后最多 256 KiB；由服务端生成正文",
    )
    started_at: Timestamp | MISSING = Field(
        default=MISSING, description="修正后的起点或时刻"
    )
    ended_at: Timestamp | None | MISSING = Field(
        default=MISSING, description="修正后的终点；null 改为瞬时事件"
    )
    timezone: str | None | MISSING = Field(
        default=MISSING, max_length=255, description="事件时区；null 清除"
    )

    @field_validator("content")
    @classmethod
    def check_text(cls, value: str) -> str:
        if not value.strip() or len(value.encode()) > 65536:
            raise PydanticCustomError("invalid_content", "正文不能为空或超过 64 KiB")
        return value

    @field_validator("timezone")
    @classmethod
    def check_timezone(cls, value: str | None) -> str | None:
        return valid_timezone(value)

    @model_validator(mode="after")
    def check_edit(self) -> Self:
        if not self.model_fields_set or (
            self.content is not MISSING and self.data is not MISSING
        ):
            raise PydanticCustomError(
                "invalid_edit", "至少修改一个字段，且不能同时提交正文和结构化数据"
            )
        return self


class RecordFilter(EventFilter):
    exclude_type: list[DataType] = Field(
        default_factory=list,
        description="排除这些记录类型；可重复，优先于 type，例如 base",
    )
    raw_data_id: Identifier | None = Field(
        default=None, description="按来源原始数据 ID 查询"
    )
    processing_id: Identifier | None = Field(default=None, description="按处理批次查询")
    producer: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^[^\x00]+$",
        description="最初生产模块 ID",
    )
    producer_version: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^[^\x00]+$",
        description="最初生产模块版本",
    )
    format: list[FormatName] = Field(
        default_factory=list,
        max_length=100,
        description="完整记录格式名；可重复，取并集",
    )
    evidence: Evidence | None = Field(default=None, description="按当前信息性质查询")
    created_after: Timestamp | None = Field(
        default=None, description="创建时间严格晚于此时刻"
    )
    updated_after: Timestamp | None = Field(
        default=None, description="更新时间严格晚于此时刻；不包含已删除记录"
    )

    @field_validator("format", mode="before")
    @classmethod
    def accept_single_format(cls, value: object) -> object:
        # 3.0/3.1 的应用可以继续传单个格式名或 null。
        if value is None:
            return []
        return [value] if isinstance(value, str) else value


class RecordStatsQuery(RecordFilter):
    group_by: Literal["type", "format", "producer", "evidence"] | None = Field(
        default=None, description="按指定字段分组计数；省略只计总数"
    )


MAX_BUCKETS = 4096
IntervalSeconds = Annotated[int, Field(strict=True, ge=1, le=86400)]


class RecordHistogramQuery(RecordFilter):
    time_match: TimeMatch = "starts_in"
    interval_seconds: IntervalSeconds

    @model_validator(mode="after")
    def check_span(self) -> Self:
        if self.start is None or self.end is None or self.time_match != "starts_in":
            raise ValueError("时间分布必须指定起止时间，且只按事件起点计数")
        if self.end - self.start > timedelta(
            seconds=self.interval_seconds * MAX_BUCKETS
        ):
            raise ValueError(f"时间分布最多返回 {MAX_BUCKETS} 个桶")
        return self


class RecordHistogram(BaseModel):
    start: Timestamp
    end: Timestamp
    interval_seconds: IntervalSeconds
    total: int = Field(ge=0)
    counts: list[Annotated[int, Field(ge=0)]] = Field(
        min_length=1, max_length=MAX_BUCKETS
    )


class RecordQuery(RecordFilter, EventQuery):
    sort_by: Literal["started_at", "updated_at", "created_at"] = Field(
        default="started_at",
        description="按事件起点、更新时间或创建时间排序；不改变事件时间筛选",
    )


class RecordPage(BaseModel):
    items: list[Record] = Field(description="当前页完整记录")
    next_cursor: str | None = Field(description="下一页游标，末页为 null")
