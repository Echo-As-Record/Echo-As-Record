"""Atomic raw-record append and remote request replay shared by compatibility paths."""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ear_contracts import NewRawRecord, new_id
from ear_contracts.sequential import NewSequentialRecord
from ear_storage_client import AppendRaw, Context, StorageClient
from ear_storage_client.remote import RemoteStorageClient
from ear_storage_client.remote_errors import CommitUnknown, ResourceLimit, ServiceUnavailable
from ear_storage_client.wire import encode_request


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
    """Submit one atomic batch; replay the same remote request on uncertain commit.

    A replay can still cause the first commit. A supplied retry check must succeed
    before resubmission; a failed check leaves the first commit's outcome unknown.
    """
    ops = [AppendRaw(r) for r in records]
    context = Context.system()
    request_id = new_id()
    # StorageClient 的基础协议没有 request_id；仅远程 SDK 支持回执重放。
    for attempt in range(3):
        try:
            if isinstance(storage, RemoteStorageClient):
                result = storage.write(ops, context, request_id=request_id)
            else:
                result = storage.write(ops, context)
            break
        except CommitUnknown as exc:
            request_id = exc.request_id
            if attempt == 2:
                return Pending(capture_id, "① 提交结果仍未知；下一轮检查 audio_ref")
            time.sleep(0.25 * 2**attempt)
            if can_retry is not None and not can_retry():
                return Pending(capture_id, "① 提交结果未知；输入验证失败，未重放")
        except ServiceUnavailable:
            return Pending(capture_id, "① 暂时不可用")
        except ResourceLimit:
            # 包括 HTTP 413 与服务端操作数/投影限制；不拆批、不输出正文。
            size = len(encode_request(ops, context).encode("utf-8"))
            return Failed(
                capture_id,
                f"① 资源限制：批次 {len(ops)} 条，正文 {size} 字节（未计 request_id）；不拆批",
            )
    else:
        raise AssertionError("unreachable")
    if result.conflict is not None:
        reason = (
            f"① 拒绝写入：{result.conflict.reason}" if include_conflict_reason else "① 拒绝写入"
        )
        return Failed(capture_id, reason)
    written = Counter(
        r.data_type for r in result.results if r.outcome == "written" and r.data_type is not None
    )
    deduplicated = sum(1 for r in result.results if r.outcome == "deduplicated")
    return Ingested(capture_id, written, deduplicated)
