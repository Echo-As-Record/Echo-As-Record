"""处理器身份和冻结的 v4 授权上限。没有运行时登记表。"""

from dataclasses import dataclass

from ..raw_data.models import RawData
from .declarations import InputRule, OutputRule, ProcessorSpec

TASK_SERVICE = "eupho.task_context"
TASK_VERSION = "3.0"
MAX_ATTEMPT = 30 * 60


@dataclass(frozen=True)
class Processor:
    id: str
    version: str
    spec: ProcessorSpec

    @property
    def service(self) -> str:
        return self.spec.service

    def matches(self, raw: RawData) -> bool:
        return self.spec.matches(raw)


# 这份不可变的 v4 快照只用于旧授权迁移和检查原输入上限。
# 不从新软件包推导历史授权；不包含算法、格式定义或可执行入口。
SPEECH = Processor(
    "demo.speech.main",
    "0.1.0",
    ProcessorSpec(
        service="demo.speech",
        version="1.0",
        inputs=[
            InputRule(
                type="audio", unformatted=True, media_types=["audio/mp4", "audio/wav"]
            )
        ],
        outputs=[
            OutputRule(type="speech", format="demo.speech.v1", evidence="inferred")
        ],
    ),
)
LEGACY = {SPEECH.id: SPEECH}
# 跨角色保留退役身份，避免重装或其他角色接管旧授权、历史和私有分区。
RENAMED = ("ear.core.main", "ear.audio.ambient", "ear.audio.asr")
RETIRED = (
    *RENAMED,
    "demo.audio.main",
    "demo.segments.main",
    "demo.conversation.main",
    "ear.daily_report.main",
)
