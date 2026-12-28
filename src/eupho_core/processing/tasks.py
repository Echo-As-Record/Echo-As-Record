"""处理任务的公共字段和固定错误。"""

from typing import Literal

from pydantic import BaseModel, Field

from ..common import Identifier, Timestamp
from ..http.errors import ErrorDefinition

INPUT_DENIED = ErrorDefinition(
    "processor-input-denied", "当前输入不在已确认范围内", 403
)
DISABLED = ErrorDefinition("processor-disabled", "处理器未启用", 403)
STALE = ErrorDefinition("processor-policy-conflict", "启用状态已变化，请重新读取", 409)
MISMATCH = ErrorDefinition("processor-mismatch", "处理器不适用于该原始数据", 422)
CONFLICT = ErrorDefinition(
    "processing-conflict", "已有在途任务、重试条件不符或请求标识冲突", 409
)


class TaskFields(BaseModel):
    id: Identifier = Field(description="处理批次 ID，对应记录的 processing_id")
    raw_data_id: Identifier = Field(description="唯一来源原始数据 ID")
    processor: str = Field(description="执行模块 ID")
    processor_version: str = Field(description="任务锁定的模块版本")
    created_at: Timestamp = Field(description="首次排队时间")
    updated_at: Timestamp = Field(description="最近状态变更时间")


class Task(TaskFields):
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"] = Field(
        description="等待、执行中、成功、失败或已取消"
    )
    attempts: int = Field(description="累计领取次数，含中断和重试")
    result_count: int | None = Field(
        description="成功提交时的记录数，成功可以为零；否则为 null"
    )
    failure: str | None = Field(description="失败分类，非失败时为 null，不含原文")
