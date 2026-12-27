"""在线处理器身份与任务服务契约。"""

from dataclasses import dataclass

from ..raw_data.models import RawData
from .declarations import ProcessorSpec

TASK_SERVICE = "eupho.task_context"
TASK_VERSION = "4.0"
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
