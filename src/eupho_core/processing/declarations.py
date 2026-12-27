"""处理器输入、输出与格式规则。"""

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


_Service = Annotated[str, AfterValidator(_service)]
_ServiceVersion = Annotated[str, AfterValidator(_pair)]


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


class FormatDefinition(_Strict):
    name: FormatName
    definition: dict[str, Any]
    template: str

    @model_validator(mode="after")
    def check(self) -> Self:
        validate_format(self.definition, self.template)
        return self
