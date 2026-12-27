"""验证获准服务的能力描述，不授予访问权，不创建安装、任务或用户状态。"""

from dataclasses import dataclass, field
from typing import Self
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import ConfigDict, Field, model_validator
from tenon_sdk import Binding

from src.tenon_rpc import Link, Rejected

from ..modules.settings import WithSettings
from ..records.storage import register_format
from .declarations import FormatDefinition, InputRule, OutputRule, ProcessorSpec
from .registry import RETIRED

PROCESSOR_SERVICE = "eupho.processor"
PROCESSOR_VERSION = "2.0"
ROLE_SERVICES = {
    PROCESSOR_SERVICE: "processor",
    "eupho.collector": "collector",
    "eupho.app": "app",
}


def role_for(services: set[str]) -> str | None:
    roles = {ROLE_SERVICES[name] for name in services if name in ROLE_SERVICES}
    if len(roles) > 1:
        raise ValueError("一个模块只能提供一种 Eupho 角色入口")
    return next(iter(roles), None)


class ProcessorDescription(WithSettings):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    inputs: list[InputRule] = Field(min_length=1, max_length=128)
    outputs: list[OutputRule] = Field(min_length=1, max_length=128)
    formats: list[FormatDefinition] = Field(max_length=128)

    @property
    def spec(self) -> ProcessorSpec:
        return ProcessorSpec(
            service=PROCESSOR_SERVICE,
            version=PROCESSOR_VERSION,
            inputs=self.inputs,
            outputs=self.outputs,
        )

    @model_validator(mode="after")
    def check(self) -> Self:
        # 由 ProcessorSpec 统一校验规则数量、重复项和输入展开上限。
        required = {r.format for r in self.spec.outputs if r.format is not None}
        names = {f.name for f in self.formats}
        if len(names) != len(self.formats) or names != required:
            raise ValueError("每种输出格式必须且只能提供一份定义和模板")
        return self


def parse_description(value: object) -> ProcessorDescription:
    # FormatDefinition 的嵌套 JSON 不能与服务返回值共享可变对象。
    return ProcessorDescription.model_validate(value).model_copy(deep=True)


def register_formats(
    conn: Connection[DictRow], description: ProcessorDescription
) -> None:
    # 在调用者事务内建立保存点，即使调用方捕获冲突也不留下半份登记。
    with conn.transaction():
        for fmt in sorted(description.formats, key=lambda f: f.name):
            register_format(conn, fmt.name, fmt.definition, fmt.template)


@dataclass(frozen=True)
class DescribedProcessor:
    binding: Binding
    description: ProcessorDescription
    generation: UUID = field(default_factory=uuid7)


def processor_bindings(link: Link) -> dict[str, Binding]:
    """只认当前消费者可见的绑定；不从历史记录反推在线服务。"""
    services: dict[str, set[str]] = {}
    candidates: dict[str, Binding] = {}
    for service in ROLE_SERVICES:
        view = link.snapshot(service)
        if view is None:
            continue
        for binding in view.bindings:
            provider = binding.provider
            services.setdefault(provider, set()).add(service)
            if service == PROCESSOR_SERVICE:
                candidates[provider] = binding
    result: dict[str, Binding] = {}
    for provider, binding in candidates.items():
        # 缺少宿主软件版本不能写入可靠的记录来源，也不能用服务版本代填。
        if (
            not binding.provider_version
            or provider == "eupho.core.main"
            or provider in RETIRED
        ):
            continue
        try:
            role = role_for(services[provider])
        except ValueError:
            continue  # 拒绝冲突提供者，不能使同一服务的其他模块下线。
        # SDK 已验证两段式版本；2.0 是此主版本最低要求。真正调用仍由 Link 精确选目标。
        if role == "processor" and binding.version.startswith("2."):
            result[provider] = binding
    return result


async def describe(link: Link, binding: Binding) -> DescribedProcessor:
    """单次探测。响应跨过撤权、换绑或角色冲突时作废，不向新提供者重发。"""
    if processor_bindings(link).get(binding.provider) != binding:
        raise Rejected("service-unavailable")
    value = await link.call(
        binding.id,
        "describe",
        {},
        target=(PROCESSOR_SERVICE, binding.provider, PROCESSOR_VERSION),
        timeout_ms=5000,
    )
    if processor_bindings(link).get(binding.provider) != binding:
        raise Rejected("service-unavailable")
    return DescribedProcessor(binding, parse_description(value))
