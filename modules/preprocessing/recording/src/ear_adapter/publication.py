"""Recording-specific capture outcomes, using the storage client's atomic batch append."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ear_contracts import NewRawRecord
from ear_contracts.sequential import NewSequentialRecord
from ear_storage_client import Context, StorageClient
from ear_storage_client.batch import BatchPending, BatchRejected, append_record_batch


@dataclass(frozen=True, slots=True)
class Ingested:
    capture_id: str
    written: Counter[str]
    """按 data_type 统计本次新写入的条数。"""
    deduplicated: int


@dataclass(frozen=True, slots=True)
class AlreadyIngested:
    capture_id: str


@dataclass(frozen=True, slots=True)
class Pending:
    """暂时不能导入（感知未完成、旧 Ear 连不上、音频文件还没找到），下一轮自动重试。"""

    capture_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class Failed:
    """需要人处理：旧 Ear 某阶段失败，或 ① 拒绝写入。不会被静默跳过。"""

    capture_id: str
    reason: str


Outcome = Ingested | AlreadyIngested | Pending | Failed


def append_capture_batch(
    capture_id: str,
    records: Sequence[NewRawRecord | NewSequentialRecord],
    *,
    storage: StorageClient,
    can_retry: Callable[[], bool] | None = None,
    include_conflict_reason: bool = True,
) -> Outcome:
    result = append_record_batch(
        records,
        storage=storage,
        context=Context.system(),
        can_retry=can_retry,
        include_conflict_reason=include_conflict_reason,
    )
    if isinstance(result, BatchPending):
        return Pending(capture_id, result.reason)
    if isinstance(result, BatchRejected):
        return Failed(capture_id, result.reason)
    return Ingested(capture_id, result.written, result.deduplicated)
