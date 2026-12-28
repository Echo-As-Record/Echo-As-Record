"""WebView 通信的 JSON 边界；只限制不可安全传递的值，不解释业务字段。"""

import math
from typing import Any, cast


def validate_json(value: object, depth: int = 0) -> None:
    if depth > 32:
        raise ValueError("excessive nesting")
    if isinstance(value, dict):
        for key, item in cast(dict[str, Any], value).items():
            if type(key) is not str or key in {"__proto__", "prototype", "constructor"}:
                raise ValueError("unsafe key")
            validate_json(key, depth + 1)
            validate_json(item, depth + 1)
    elif isinstance(value, list):
        for element in cast(list[Any], value):
            validate_json(element, depth + 1)
    elif isinstance(value, str):
        if "\0" in value:
            raise ValueError("invalid string")
        value.encode("utf-8")
    elif not (
        value is None
        or type(value) is bool
        or (type(value) is int and abs(value) < 2**53)
        or (type(value) is float and math.isfinite(value))
    ):
        raise ValueError("not a portable JSON value")
