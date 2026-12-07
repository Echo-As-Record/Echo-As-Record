"""查询条件与查询结果。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Literal

from ear_contracts import (
    DependencyRecord,
    RawRecord,
    SemanticRecord,
    SystemRecord,
    VersionRef,
)
from ear_contracts.sequential import SequentialRecord

from ear_storage_client.errors import InvalidRequest

MAX_LIMIT = 1000


def _require_utc(value: datetime, name: str) -> None:
    offset = value.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise InvalidRequest(f"{name} 必须是 UTC 时间")


@dataclass(frozen=True, slots=True)
class TimeRange:
    """半开区间 [start, end)。"""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        _require_utc(self.start, "start")
        _require_utc(self.end, "end")
        if self.end < self.start:
            raise InvalidRequest("end 早于 start")

    def overlaps(self, start: datetime, end: datetime) -> bool:
        """数据的时间段 [start, end] 是否命中本区间（contracts/records/raw-record 的规则）。

        单点数据（start == end）满足 self.start <= start < self.end 即命中；
        有时长的数据满足 start < self.end 且 end > self.start 即命中。
        本区间为空（self.start == self.end，即 [t, t)）时什么都不命中。
        """
        if self.start == self.end:
            return False
        if start == end:
            return self.start <= start < self.end
        return start < self.end and end > self.start


@dataclass(frozen=True, slots=True)
class Query:
    """按数据类型查询。可用于原始数据、有版本的数据（只看当前版本）和系统记录。

    - time：按数据的时间段过滤；没有时间的数据不会命中。归属关系的时间由 ① 从它的原始数据复制。
    - where：payload 顶层字段等值过滤，例如 {"target_id": 人物 id}。
    - contains：payload 顶层数组字段包含某个值，例如 {"references": 声纹 id}。
    - unreferenced_by=(类型, 字段)：只返回 id 没有出现在该类型任何未被替代对象的该字段里的数据。
      引用方支持 raw_record 和有版本类型；原始记录全部有效，有版本类型只看未替代的当前版。
      例如 ("attribution", "subject_id") 查未归属点，("gps_geocode", "gps_point_id") 查未编码点。
    - source_user：只用于非时序的直接原始数据。
    - collection_channel_id：时序记录的具体采集渠道标识；先过滤再排序、分页。
    - include_superseded：有版本的数据默认不返回已被整体替代的对象。
    - order：time 按 event_start（没有时间的排在最后）再按 id；id 按 id（UUIDv7 大致按创建时间）。
    """

    data_type: str
    time: TimeRange | None = None
    where: Mapping[str, Any] = field(default_factory=dict)
    contains: Mapping[str, Any] = field(default_factory=dict)
    unreferenced_by: tuple[str, str] | None = None
    source_user: str | None = None
    include_superseded: bool = False
    order: Literal["time", "id"] = "time"
    limit: int = 100
    cursor: str | None = None
    collection_channel_id: str | None = None

    def __post_init__(self) -> None:
        if self.collection_channel_id is not None and (
            not isinstance(self.collection_channel_id, str)
            or not self.collection_channel_id.strip()
        ):
            raise InvalidRequest("collection_channel_id must not be blank")
        if not 1 <= self.limit <= MAX_LIMIT:
            raise InvalidRequest(f"limit 必须在 1～{MAX_LIMIT} 之间")
        if self.order not in ("time", "id"):
            raise InvalidRequest(f"未知的 order：{self.order!r}")
        object.__setattr__(self, "where", MappingProxyType(dict(self.where)))
        object.__setattr__(self, "contains", MappingProxyType(dict(self.contains)))


QueryItem = SequentialRecord | RawRecord | SemanticRecord | SystemRecord


@dataclass(frozen=True, slots=True)
class Page:
    items: tuple[QueryItem, ...]
    next_cursor: str | None
    """还有下一页时，把它放进 Query.cursor 再查一次；游标不透明，不要解析。"""


@dataclass(frozen=True, slots=True)
class StaleDependency:
    """一条已经过时的依赖登记。

    - 整个对象的依赖（fields 为 None）：登记的被依赖方版本已经不是被依赖方的当前版本，
      或被依赖方已被整体替代。
    - 字段依赖（fields 不为 None）：所选字段中任一字段的值与当前版本不同（缺失与 null 不同），
      或被依赖方已被整体替代（此时无论字段值是否相同都过时）。

    前四个字段的位置和含义与旧版相同；fields 是新增的可选字段，缺省 None。
    """

    dependent: VersionRef
    depends_on: VersionRef
    """登记时的被依赖方版本。"""
    current_version: int
    """被依赖方现在的当前版本。"""
    target_superseded: bool
    """被依赖方已被整体替代。"""
    fields: tuple[str, ...] | None = None
    """依赖登记中的 fields（与 DependencyRecord.fields 相同）；None 表示依赖整个对象。"""

    @property
    def whole_object(self) -> bool:
        return self.fields is None


@dataclass(frozen=True, slots=True)
class DependencySet:
    """一个依赖方版本已登记的完整依赖集。

    用于区分「登记过空集」（dependencies 为空元组）与「从未登记」（读取接口返回 None）。
    registered_by、registered_at 是这一依赖集最近一次实际写入（结果为 written）的登记方
    和时间；同一集合重复登记为 unchanged，不改变它们。
    """

    dependent: VersionRef
    dependencies: tuple[DependencyRecord, ...]
    registered_by: str
    registered_at: datetime

    @property
    def empty(self) -> bool:
        """显式登记的空集。"""
        return not self.dependencies
