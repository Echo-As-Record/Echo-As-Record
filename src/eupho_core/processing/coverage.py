"""4.1 部分成功摘要。处理单元由模块定义，不从记录数推测覆盖情况。"""

from datetime import timedelta
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..raw_data.models import RawData

MAX_GAPS = 128
UnitCount = Annotated[int, Field(ge=1, le=2**31 - 1)]


class Gap(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True
    )
    start_ms: int = Field(ge=0, description="相对原件起点的毫秒偏移，含")
    end_ms: int = Field(gt=0, description="相对原件起点的毫秒偏移，不含")
    reason: str = Field(
        pattern=r"^[a-z][a-z0-9]*([_-][a-z0-9]+)*$",
        max_length=64,
        description="处理器定义的公开原因码",
    )


class PartialSummary(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True
    )
    succeeded_units: UnitCount = Field(description="正常处理的单元数，含正常空结果")
    failed_units: UnitCount = Field(description="失败单元总数，不受明细上限影响")
    gaps_truncated: bool = Field(description="可定位的缺口是否超过明细上限")


class Coverage(PartialSummary):
    gaps: list[Gap] = Field(
        max_length=MAX_GAPS, description="按时间排列的缺失区间；无法定位时为空数组"
    )

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if len(self.gaps) > self.failed_units or (
            self.gaps_truncated
            and (len(self.gaps) != MAX_GAPS or self.failed_units <= MAX_GAPS)
        ):
            raise ValueError("inconsistent gap count")
        previous = 0
        for gap in self.gaps:
            if not previous <= gap.start_ms < gap.end_ms:
                raise ValueError("invalid or overlapping gaps")
            previous = gap.end_ms
        return self

    def check_source(self, raw: RawData) -> None:
        if not self.gaps:
            return
        if raw.ended_at is None:
            raise ValueError("point input has no time range")
        # 只对时长向上取整，避免浮点舍入改变半开区间的边界。
        duration = raw.ended_at - raw.started_at
        limit = -(-duration // timedelta(milliseconds=1))
        if self.gaps[-1].end_ms > limit:
            raise ValueError("gap outside input")
