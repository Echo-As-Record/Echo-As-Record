"""记录格式的纯校验与渲染。只解释受限的 JSON Schema 2020-12，不加载引用。"""

import json
import re
from typing import TypeGuard

from pydantic import JsonValue

_LIMIT = 64 * 1024
_KEYWORDS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"minLength", "maxLength", "enum"},
    "number": {"minimum", "maximum", "enum"},
    "integer": {"minimum", "maximum", "enum"},
    "boolean": {"enum"},
}


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("记录格式、模板或数据不符合约束")


def _text(value: object, budget: int) -> str:
    if not isinstance(value, str) or len(value) > budget or "\0" in value:
        raise ValueError("文本无效或超长")
    return value


def _remaining(value: JsonValue, budget: int, depth: int = 0) -> int:
    """按紧凑 UTF-8 JSON 计量（ensure_ascii=False），从根开始最多 16 层容器。"""
    if isinstance(value, (dict, list)):
        _require(depth < 16)
        budget -= 2 + max(0, len(value) - 1)  # 括号和逗号
        _require(budget >= 0)
        if isinstance(value, dict):
            for key, item in value.items():
                budget = _remaining(_text(key, budget), budget, depth + 1) - 1
                budget = _remaining(item, budget, depth + 1)
        else:
            for item in value:
                budget = _remaining(item, budget, depth + 1)
    else:
        if isinstance(value, str):
            _text(value, budget)
        else:
            _require(value is None or type(value) in (int, float, bool))
        budget -= len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode())
    _require(budget >= 0)
    return budget


def _object(value: JsonValue) -> dict[str, JsonValue]:
    if isinstance(value, dict):
        return value
    raise ValueError("需要 JSON 对象")


def _number(value: JsonValue) -> TypeGuard[int | float]:
    return type(value) in (int, float)


def _bound(schema: dict[str, JsonValue], name: str) -> int | float | None:
    if name not in schema:
        return None
    value = schema[name]
    if not _number(value):
        raise ValueError("约束必须是数字")
    if name not in ("minimum", "maximum"):
        _require(type(value) is int and value >= 0)
    return value


class _Rule:
    """一次解析定义；数组中的每个元素复用已解析的子规则和枚举集合。"""

    def __init__(self, schema: dict[str, JsonValue]):
        kind = schema.get("type")
        if not isinstance(kind, str) or kind not in _KEYWORDS:
            raise ValueError("不支持的记录字段类型")
        self.kind = kind
        _require(schema.keys() <= _KEYWORDS[kind] | {"type", "title", "description"})
        for name in ("title", "description"):
            _require(isinstance(schema.get(name, ""), str))
        self.fields: dict[str, _Rule] = {}
        self.required: set[str] = set()
        self.extra = True
        self.items: _Rule | None = None
        self.low: int | float | None = None
        self.high: int | float | None = None
        self.choices: set[JsonValue] = set()
        if kind == "object":
            props = _object(schema.get("properties", {}))
            self.fields = {k: _Rule(_object(v)) for k, v in props.items()}
            required = schema.get("required", [])
            if not isinstance(required, list):
                raise ValueError("required 必须是数组")
            self.required = {_text(k, _LIMIT) for k in required}
            _require(
                len(self.required) == len(required) and self.required <= props.keys()
            )
            extra = schema.get("additionalProperties", True)
            if not isinstance(extra, bool):
                raise ValueError("additionalProperties 必须是布尔值")
            self.extra = extra
        elif kind == "array":
            self.items = _Rule(_object(schema.get("items")))

        for lo, hi in (
            ("minimum", "maximum"),
            ("minItems", "maxItems"),
            ("minLength", "maxLength"),
        ):
            if lo in schema or hi in schema:
                self.low, self.high = _bound(schema, lo), _bound(schema, hi)
                _require(self.low is None or self.high is None or self.low <= self.high)
        if "enum" in schema:
            choices = schema["enum"]
            if not isinstance(choices, list) or not choices:
                raise ValueError("enum 必须是非空数组")
            for choice in choices:
                self.check(choice)
            self.choices = set(choices)
            _require(len(self.choices) == len(choices))

    def check(self, value: JsonValue) -> None:
        if self.kind == "object":
            obj = _object(value)
            _require(self.required <= obj.keys())
            for key, child in obj.items():
                if key in self.fields:
                    self.fields[key].check(child)
                else:
                    _require(self.extra)
            return
        if self.items is not None:
            if not isinstance(value, list):
                raise ValueError("字段必须是数组")
            self._bounds(len(value))
            for child in value:
                self.items.check(child)
            return
        if self.kind == "string":
            self._bounds(len(_text(value, 4 * _LIMIT)))
        elif self.kind == "boolean":
            _require(isinstance(value, bool))
        else:
            if not _number(value):
                raise ValueError("字段必须是数字")
            _require(self.kind == "number" or value.is_integer())
            self._bounds(value)
        _require(not self.choices or value in self.choices)

    def _bounds(self, value: float) -> None:
        _require(self.low is None or value >= self.low)
        _require(self.high is None or value <= self.high)


def _compile(schema: dict[str, JsonValue], template: str) -> tuple[_Rule, list[str]]:
    budget = _LIMIT - len(_text(template, _LIMIT).encode())
    _require(budget > 0 and bool(template.strip()))
    _remaining(schema, budget)
    root = _object(schema).copy()
    if "$schema" in root:
        _require(root.pop("$schema") == "https://json-schema.org/draft/2020-12/schema")
    rule = _Rule(root)
    _require(rule.kind == "object")
    # 偶数项为字面文本，奇数项为字段名；拒绝属性访问、格式串及不匹配的括号。
    parts = re.split(r"\{([^\W\d]\w*)\}", template)
    for i, part in enumerate(parts):
        if i % 2:
            _require(
                part in rule.required
                and rule.fields[part].kind not in ("object", "array")
            )
        else:
            _require("{" not in part and "}" not in part)
    return rule, parts


def validate_format(schema: dict[str, JsonValue], template: str) -> None:
    _compile(schema, template)


def render_content(
    schema: dict[str, JsonValue], template: str, data: dict[str, JsonValue]
) -> str:
    rule, parts = _compile(schema, template)
    _remaining(data, 4 * _LIMIT)
    rule.check(data)
    remaining = _LIMIT
    for i, part in enumerate(parts):
        if i % 2:
            value = data[part]
            parts[i] = (
                value if isinstance(value, str) else json.dumps(value, allow_nan=False)
            )
        remaining -= len(parts[i].encode())
        _require(remaining >= 0)
    content = "".join(parts)
    _require(bool(content.strip()))
    return content
