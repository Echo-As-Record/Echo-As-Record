"""服务输入、输出与格式规则；旧版特有字段只供 v4 授权迁移验证。"""

import re
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from ..raw_data.models import DataType, FormatName, MediaType, RawData
from ..records.formats import validate_format

_LIMIT = 128
_SEGMENT = TypeAdapter(DataType)
# 旧快照中的保留服务仅用于历史数据校验。
_CORE_SERVICES = {"ear.context", "ear.processing", "ear.speech_input"}
STATIC_SERVICES = _CORE_SERVICES | {"ear.task_context"}


def _service(value: str) -> str:
    parts = value.split(".")
    if len(parts) != 2:
        raise ValueError("服务身份必须由两段组成")
    for part in parts:
        _SEGMENT.validate_python(part)
    return value


def _pair(value: str) -> str:
    if not re.fullmatch(r"(0|[1-9][0-9]{0,9})\.(0|[1-9][0-9]{0,9})", value) or any(
        int(n) >= 2**32 for n in value.split(".")
    ):
        raise ValueError("服务版本必须是无前导零的两段 u32")
    return value


def _software(value: str) -> str:
    # Tenon 的包和模块分别使用 SemVer，三个核心数字为 u64。
    match = re.fullmatch(
        r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
        r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
        value,
    )
    if not match or any(int(match[i]) >= 2**64 for i in (1, 2, 3)):
        raise ValueError("软件版本必须是有效的 SemVer")
    if match[4] and any(re.fullmatch("0[0-9]+", part) for part in match[4].split(".")):
        raise ValueError("数字预发布标识不能有前导零")
    return value


_Service = Annotated[str, AfterValidator(_service)]
_ServiceVersion = Annotated[str, AfterValidator(_pair)]
_SoftwareVersion = Annotated[str, Field(max_length=128), AfterValidator(_software)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class InputRule(_Strict):
    type: DataType
    formats: list[FormatName] | None = Field(
        default=None, min_length=1, max_length=_LIMIT
    )
    unformatted: bool = False
    media_types: list[MediaType] | None = Field(
        default=None, min_length=1, max_length=_LIMIT
    )

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.unformatted and self.formats is not None:
            raise ValueError("unformatted 与 formats 互斥")
        for values in (self.formats, self.media_types):
            if values is not None and len(values) != len(set(values)):
                raise ValueError("输入条件包含重复候选值")
        return self

    def matches(self, raw: RawData) -> bool:
        return (
            raw.type == self.type
            and (not self.unformatted or raw.format is None)
            and (self.formats is None or raw.format in self.formats)
            and (self.media_types is None or raw.media_type in self.media_types)
        )


class OutputRule(_Strict):
    type: DataType
    format: FormatName | None = None
    evidence: Literal["observed", "computed", "inferred"]

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.type == "base":
            raise ValueError("只有 Core 能创建基础记录")
        return self


class ProcessorSpec(_Strict):
    service: _Service
    version: _ServiceVersion
    inputs: list[InputRule] = Field(min_length=1, max_length=_LIMIT)
    outputs: list[OutputRule] = Field(min_length=1, max_length=_LIMIT)

    @model_validator(mode="after")
    def check(self) -> Self:
        # 相交的规则可以同时命中；只拒绝完全相同的规则，候选顺序不影响身份。
        keys = {
            (
                r.type,
                r.unformatted,
                frozenset(r.formats or ()),
                frozenset(r.media_types or ()),
            )
            for r in self.inputs
        }
        if len(keys) != len(self.inputs):
            raise ValueError("重复输入规则")
        # 未限制的条件、仅无格式各占一个位置，无需构造笛卡尔积。
        atoms = sum(
            len(r.formats or (None,)) * len(r.media_types or (None,))
            for r in self.inputs
        )
        if atoms > _LIMIT:
            raise ValueError("输入条件展开后超过 128 项")
        if len({(r.type, r.format, r.evidence) for r in self.outputs}) != len(
            self.outputs
        ):
            raise ValueError("重复输出规则")
        return self

    def matches(self, raw: RawData) -> bool:
        return any(rule.matches(raw) for rule in self.inputs)

    def allows(self, kind: str, format: str | None, evidence: str) -> bool:
        return any(
            (r.type, r.format, r.evidence) == (kind, format, evidence)
            for r in self.outputs
        )


class V4ProcessorSpec(ProcessorSpec):
    """只验证旧库中的快照，不参与运行时 describe、服务选取和任务交付。"""

    task_protocol: Literal["1.0", "1.1"] | None = None
    proof_binding: Literal["package-v1"] | None = None
    context_fields: list[Literal["scope", "device_capture"]] | None = Field(
        default=None, min_length=1, max_length=2
    )

    @model_validator(mode="after")
    def old_contract(self) -> Self:
        if self.proof_binding and self.task_protocol is None:
            raise ValueError("proof binding requires an executable processor")
        if self.context_fields and (
            self.task_protocol is None
            or len(set(self.context_fields)) != len(self.context_fields)
        ):
            raise ValueError("invalid task context fields")
        reserved = _CORE_SERVICES if self.task_protocol is None else STATIC_SERVICES
        if self.service in reserved:
            raise ValueError("不能声明 Core 的保留服务")
        return self


class FormatDefinition(_Strict):
    name: FormatName
    definition: dict[str, Any]
    template: str

    @model_validator(mode="after")
    def check(self) -> Self:
        validate_format(self.definition, self.template)
        return self


class DeclaredProcessor(_Strict):
    id: str
    name: str
    version: _SoftwareVersion
    spec: ProcessorSpec
    formats: list[FormatDefinition] = Field(
        default_factory=list[FormatDefinition], max_length=_LIMIT
    )

    @model_validator(mode="after")
    def check(self) -> Self:
        names = {f.name for f in self.formats}
        if len(names) != len(self.formats) or not names <= {
            r.format for r in self.spec.outputs
        }:
            raise ValueError("格式定义重复或未用于输出")
        return self
