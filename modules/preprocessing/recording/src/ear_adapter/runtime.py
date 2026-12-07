"""一轮导入：列出录音 → 判断能否导入 → 取声纹和音频位置 → 转换 → 整批写入 ①。"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path

from ear_collect_legacy.ear_api import Capture, CaptureEvidence, SpeakerResolution
from ear_collect_legacy.selection import capture_selection, validate_capture_id
from ear_collect_legacy.source import (
    AudioLocator,
    EarSource,
    SourceProtocolError,
    SourceUnavailable,
    matched_captures,
)
from ear_contracts import SYSTEM
from ear_contracts.sequential import NewSequentialRecord
from ear_preprocessing_support.publish import (
    AlreadyIngested,
    Failed,
    Ingested,
    Outcome,
    Pending,
    append_capture_batch,
)
from ear_storage_client import PermissionDenied, Query, StorageClient
from ear_storage_client.remote_errors import ServiceUnavailable

from ear_adapter._audio_config import AdapterConfig
from ear_adapter.convert import (
    Blocked,
    Waiting,
    audio_ref_id,
    capture_records,
    context_records,
    readiness,
)

logger = logging.getLogger("ear_adapter")
# 旧 Ear 的固定输入类型；新增独立适配器不扩大本进程的权限要求。
READ_TYPES = (
    "audio_ref",
    "transcript_segment",
    "local_speaker",
    "voiceprint",
    "ambient_sound",
    "gps_point",
    "phone_info",
)


def require_read_access(storage: StorageClient) -> None:
    try:
        for data_type in READ_TYPES:
            storage.query(Query(data_type, limit=1))
    except PermissionDenied:
        raise PermissionDenied("adapter 需要全部七种原始类型的 read_types 授权") from None


def new_context_records(
    evidence: CaptureEvidence, capture: Capture, *, storage: StorageClient, config: AdapterConfig
) -> list[NewSequentialRecord]:
    records: list[NewSequentialRecord] = []
    for batch in batched(context_records(evidence, capture, config), 100):
        existing = storage.get_many([r.id for r in batch])
        records.extend(r for r in batch if r.id not in existing)
    return records


def ingest_capture(
    capture_id: str,
    *,
    source: EarSource,
    storage: StorageClient,
    locator: AudioLocator,
    config: AdapterConfig,
) -> Outcome:
    validate_capture_id(capture_id)
    try:
        return _ingest_capture(
            capture_id, source=source, storage=storage, locator=locator, config=config
        )
    except ValueError:
        # 包括外层/内层 Pydantic 及转换校验；绝不输出 input_value/正文。
        raise SourceProtocolError() from None


def _ingest_capture(
    capture_id: str,
    *,
    source: EarSource,
    storage: StorageClient,
    locator: AudioLocator,
    config: AdapterConfig,
) -> Outcome:
    try:
        evidence = source.read_capture(capture_id)
        captures = matched_captures(evidence, capture_id)
        # capture 数量仍由 readiness 判定；匹配校验先于任何音频/声纹读取及去重。
        if len(captures) == 1 and storage.get(audio_ref_id(captures[0], config)) is not None:
            # 音频整批已导入：只补写迟到的 Context。
            records = new_context_records(evidence, captures[0], storage=storage, config=config)
            if not records:
                return AlreadyIngested(capture_id)
        else:
            state = readiness(evidence)
            if isinstance(state, Waiting):
                return Pending(capture_id, state.reason)
            if isinstance(state, Blocked):
                return Failed(capture_id, state.reason)
            capture = state.capture
            audio_file = locator.locate(capture)
            if audio_file is None:
                return Pending(capture_id, "在 Brain inbox 里找不到大小和哈希都对得上的音频文件")
            embeddings = {
                r.resolution_id: source.read_embedding(r.resolution_id)
                for r in evidence.of_type("speaker_resolution", SpeakerResolution)
                if r.embedding_ref is not None
            }
            records = capture_records(
                evidence, audio_file=audio_file, embeddings=embeddings, config=config
            )
    except SourceUnavailable:
        return Pending(capture_id, "旧 Ear 暂时不可用")
    except ServiceUnavailable:
        return Pending(capture_id, "① 暂时不可用")

    return append_capture_batch(capture_id, records, storage=storage)


@dataclass
class Report:
    outcomes: list[Outcome] = field(default_factory=list)
    storage_error: str | None = None
    source_error: str | None = None
    """列出录音这一步就失败时的原因（旧 Ear 连不上）。"""

    def summary(self) -> dict[str, object]:
        written: Counter[str] = Counter()
        for o in self.outcomes:
            if isinstance(o, Ingested):
                written.update(o.written)
        kinds = Counter(type(o).__name__ for o in self.outcomes)
        return {
            "captures": dict(kinds),
            "written": dict(sorted(written.items())),
            "pending": [(o.capture_id, o.reason) for o in self.outcomes if isinstance(o, Pending)],
            "failed": [(o.capture_id, o.reason) for o in self.outcomes if isinstance(o, Failed)],
            "source_error": self.source_error,
            "storage_error": self.storage_error,
        }


class Runner:
    """反复调用 run_once。进程内记住已导入的录音，避免每轮重读；重启后靠 ① 的去重兜底。"""

    def __init__(
        self,
        *,
        source: EarSource,
        storage: StorageClient,
        locator: AudioLocator,
        config: AdapterConfig,
        delivery_db: Path | None = None,
    ) -> None:
        self.source = source
        self.storage = storage
        self.locator = locator
        self.config = config
        self.done: set[str] = set()
        self.delivery_db = delivery_db
        self.receipt_cursor = 0
        self.recheck_at: dict[str, float] = {}

    def run_once(
        self,
        *,
        capture_ids: Sequence[str] | None = None,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> Report:
        selected = capture_selection(capture_ids)  # 冻结、去重、校验先于任何 IO。
        report = Report()
        try:
            require_read_access(self.storage)
        except ServiceUnavailable:
            report.storage_error = "① 暂时不可用"
            return report
        try:
            identifiers = (
                [summary.capture_id for summary in self.source.list_captures()]
                if selected is None
                else selected
            )
        except SourceUnavailable:
            report.source_error = "旧 Ear 暂时不可用"
            _log("source_unavailable", reason=report.source_error)
            return report
        if self.delivery_db is not None and self.delivery_db.is_file():
            try:
                uri = self.delivery_db.resolve().as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    for seq, received_id in db.execute(
                        "SELECT seq, capture_id FROM receipts WHERE seq > ? ORDER BY seq",
                        (self.receipt_cursor,),
                    ):
                        self.done.discard(received_id)
                        self.receipt_cursor = seq
            except sqlite3.Error:
                _log("delivery_receipts_unavailable")
        for capture_id in identifiers:
            if should_stop():
                break
            if capture_id in self.done and time.monotonic() < self.recheck_at[capture_id]:
                continue
            outcome = ingest_capture(
                capture_id,
                source=self.source,
                storage=self.storage,
                locator=self.locator,
                config=self.config,
            )
            report.outcomes.append(outcome)
            if isinstance(outcome, Ingested | AlreadyIngested):
                self.done.add(capture_id)
                self.recheck_at[capture_id] = time.monotonic() + (3600 if self.delivery_db else 300)
            _log_outcome(outcome)
        return report


def _log(message: str, **fields: object) -> None:
    entry = {"module": "adapter", "event_id": None, "root_feedback_id": SYSTEM, "depth": 0}
    entry.update(message=message, **fields)
    logger.info(json.dumps(entry, ensure_ascii=False, default=str))


def _log_outcome(outcome: Outcome) -> None:
    match outcome:
        case Ingested(capture_id, written, deduplicated):
            _log(
                "ingested", capture_id=capture_id, written=dict(written), deduplicated=deduplicated
            )
        case AlreadyIngested(capture_id):
            _log("already_ingested", capture_id=capture_id)
        case Pending(capture_id, reason):
            _log("pending", capture_id=capture_id, reason=reason)
        case Failed(capture_id, reason):
            _log("failed", capture_id=capture_id, reason=reason)


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
