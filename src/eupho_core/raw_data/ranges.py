"""HTTP 与 Context 共用的单个字节范围；端点在内部一律用左闭右开。"""

import re
from typing import NamedTuple

from ..http.errors import ApiError, ErrorDefinition

UNSATISFIABLE = ErrorDefinition("range-not-satisfiable", "无法满足原件字节范围", 416)


class Span(NamedTuple):
    start: int
    stop: int

    @property
    def size(self) -> int:
        return self.stop - self.start


def _number(text: str) -> int:
    # 合法十进制数可能很长。超过 bigint 的值只需参与截断或越界判断。
    digits = text.lstrip("0")
    return 2**63 if len(digits) > 19 else int(digits or "0")


def select_range(value: str | None, size: int) -> Span:
    if value is None:
        return Span(0, size)
    match = re.fullmatch(
        r"bytes=([0-9]*)-([0-9]*)", value.strip(" \t"), re.IGNORECASE | re.ASCII
    )
    if not match or not size:
        raise ApiError(UNSATISFIABLE)
    first, last = match.groups()
    if first:
        start = _number(first)
        stop = min(_number(last) + 1, size) if last else size
    else:
        start, stop = max(0, size - _number(last)), size
    if start >= stop:
        raise ApiError(UNSATISFIABLE)
    return Span(start, stop)
