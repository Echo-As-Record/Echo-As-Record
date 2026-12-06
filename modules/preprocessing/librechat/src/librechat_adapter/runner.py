"""一轮导入：决定全量/增量 → 读取导出流 → 写入 → 只在整轮完整成功后推进水位。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import Any, BinaryIO

from ear_collect_librechat.sources import CommandSource, ExportRequest, ExportSource
from ear_collect_librechat.wire import HeaderFrame, ProtocolError, StreamError, parse_frame
from ear_materials import Delivery, Inbox, MaterialRejected, MaterialUnavailable
from ear_storage_client import Query, StorageClient
from ear_storage_client.remote_errors import ServiceUnavailable

from librechat_adapter.engine import (
    ExportFailed,
    Ingestor,
    IngestReport,
    SourceVersionError,
    StorageRejected,
    StreamIncomplete,
)
from librechat_adapter.materials import SnapshotRoute, SnapshotTooLarge, delivery_lines
from librechat_adapter.registry import CHAT_TYPES
from librechat_adapter.state import AlreadyRunning, RoutingMismatch, RunState, State
from librechat_adapter.volume import VolumeError

EXIT_OK = 0
EXIT_RETRY = 1
EXIT_CONFIG = 2
EXIT_VERSION = 3


def preflight(storage: StorageClient) -> None:
    """显式验证三类聊天数据的读权限与登记；不能用“按 id 读不到”冒充没有数据。"""
    for data_type in CHAT_TYPES:
        storage.query(Query(data_type, limit=1))


@dataclass(slots=True)
class RunResult:
    mode: str | None
    status: str
    exit_code: int
    report: IngestReport | None = None
    advanced: bool = False
    material_limit_bytes: int | None = None

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": self.status,
            "mode": self.mode,
            "watermark_advanced": self.advanced,
        }
        if self.material_limit_bytes is not None:
            out["material_limit_bytes"] = self.material_limit_bytes
        if self.report is not None:
            out["report"] = self.report.summary()
        return out


class Runner:
    def __init__(
        self,
        *,
        source: ExportSource,
        ingestor: Ingestor,
        state: RunState | None = None,
        full_every: timedelta | None = timedelta(hours=168),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        material_root: Path | None = None,
    ) -> None:
        self.source = source
        self.ingestor = ingestor
        self.state = state
        self.full_every = full_every
        self.clock = clock
        self.material_root = material_root

    def run_once(self, *, force_full: bool = False) -> RunResult:
        try:
            with self.state.lock() if self.state is not None else nullcontext():
                if self.material_root is not None:
                    return self._run_routed(force_full)
                if self.state is not None:
                    self.state.check_route(None)
                return self._run(force_full)
        except RoutingMismatch:
            return RunResult(None, "material_route_mismatch", EXIT_CONFIG)
        except AlreadyRunning:
            return RunResult(None, "busy", EXIT_RETRY)

    def _plan(self, force_full: bool, state: State, now: datetime) -> ExportRequest:
        due = self.full_every is not None and (
            state.last_full_at is None or now - state.last_full_at >= self.full_every
        )
        if force_full or state.watermark is None or due:
            return ExportRequest("full")
        return ExportRequest("incremental", state.watermark)

    def _run(self, force_full: bool) -> RunResult:
        now = self.clock()
        state = self.state.load() if self.state is not None else State()
        request = self._plan(force_full, state, now)
        report: IngestReport | None = None
        try:
            with self.source.open(request) as lines:
                report = self.ingestor.ingest(lines)
        except StreamError as exc:
            return self._stream_failure(request.mode, exc)
        except VolumeError:
            return RunResult(request.mode, "volume_error", EXIT_CONFIG)
        except ServiceUnavailable:
            return RunResult(request.mode, "storage_unavailable", EXIT_RETRY, report)
        if not report.complete:
            return RunResult(request.mode, "incomplete", EXIT_RETRY, report)
        advanced = False
        if self.state is not None and report.watermark is not None:
            self.state.save(
                State(
                    watermark=report.watermark,
                    last_full_at=now if request.mode == "full" else state.last_full_at,
                )
            )
            advanced = True
        if report.rejected:
            return RunResult(request.mode, "complete_with_rejections", EXIT_RETRY, report, advanced)
        return RunResult(request.mode, "complete", EXIT_OK, report, advanced)

    @staticmethod
    def _stream_failure(mode: str | None, exc: StreamError) -> RunResult:
        if isinstance(exc, SnapshotTooLarge):
            return RunResult(
                mode, "material_too_large", EXIT_CONFIG, material_limit_bytes=exc.limit
            )
        if isinstance(exc, SourceVersionError):
            return RunResult(mode, "version_mismatch", EXIT_VERSION, exc.report)
        if isinstance(exc, ExportFailed):
            retry = exc.code == "runtime_error"
            status = "export_failed" if retry else "export_rejected"
            return RunResult(mode, status, EXIT_RETRY if retry else EXIT_CONFIG, exc.report)
        if isinstance(exc, ProtocolError):
            return RunResult(mode, "protocol_error", EXIT_CONFIG, exc.report)
        if isinstance(exc, StorageRejected):
            return RunResult(mode, "storage_rejected", EXIT_RETRY, exc.report)
        return RunResult(mode, "incomplete", EXIT_RETRY, exc.report)

    def _run_routed(self, force_full: bool) -> RunResult:
        state = self.state
        source = self.source
        root = self.material_root
        if state is None or not isinstance(source, CommandSource) or root is None:
            raise RoutingMismatch("持久导出需要对应设备的状态和受信导出命令")
        if not self.ingestor.volume.durable:
            raise RoutingMismatch("持久导出需要持久文件卷写入")

        mode: str | None = None
        report: IngestReport | None = None
        advanced = False
        try:
            route = SnapshotRoute(
                root, self.ingestor.volume.root, self.ingestor.config.collection_channel_id
            )
            state.check_route(root, route.target)
            inbox = Inbox(root)
            state.check_route(root, route.target, bind=True)
            progress = state.load(strict=True)

            # The per-source lock spans both the inbox ack and the source fetch. Each invocation
            # handles at most one snapshot and returns immediately if it drained pending work.
            def handle(delivery: Delivery, stream: BinaryIO) -> None:
                nonlocal mode, report, advanced
                route.validate_delivery(delivery)
                material_id = delivery.material.material_id
                captured = datetime.fromisoformat(delivery.material.captured_at)
                if material_id == progress.snapshot_id:
                    if captured != progress.snapshot_started_at:
                        raise MaterialUnavailable("inconsistent LibreChat snapshot identity")
                    # The process can die after the business writes and state replacement but
                    # before the inbox ack. Do not ingest again, even on a retry of fsync.
                    state.save(progress, durable=True)
                    return
                if (
                    progress.snapshot_started_at is not None
                    and captured <= progress.snapshot_started_at
                ):
                    raise MaterialUnavailable("older LibreChat snapshot cannot be replayed")
                limit = self.ingestor.config.max_line_bytes
                with closing(delivery_lines(stream, limit)) as lines:
                    first = next((raw for raw in lines if raw.strip()), "")
                    header = parse_frame(first)
                    if not isinstance(header, HeaderFrame) or header.started_at != captured:
                        raise ProtocolError("持久导出头与材料不符")
                    if header.since != (
                        progress.watermark if header.mode == "incremental" else None
                    ):
                        raise ProtocolError("持久导出与当前水位不符")
                    mode = header.mode
                    report = self.ingestor.ingest(chain((first,), lines))
                if not report.complete or report.rejected or report.watermark is None:
                    # Immutable bytes cannot be refreshed here. Never acknowledge a partial
                    # or ambiguous write and then let a newer export jump ahead of it.
                    exc = StreamIncomplete("持久导出未确认完整入库")
                    exc.report = report
                    raise exc
                state.save(
                    State(
                        report.watermark,
                        captured if mode == "full" else progress.last_full_at,
                        captured,
                        material_id,
                    ),
                    durable=True,
                )
                advanced = True

            status = inbox.deliver_once(route.target, handle)
            if status == "idle":
                request = self._plan(force_full, progress, self.clock())
                mode = request.mode
                receipt = route.capture(
                    inbox,
                    source,
                    request,
                    self.ingestor,
                    previous_started_at=progress.snapshot_started_at,
                    previous_watermark=progress.watermark,
                )
                if receipt.state != "accepted":
                    raise MaterialUnavailable("unexpected prior LibreChat material receipt")
                status = inbox.deliver_once(route.target, handle)
            if status == "dispatched":
                return RunResult(mode, "complete", EXIT_OK, report, advanced)
            if status == "busy":
                return RunResult(mode, "material_busy", EXIT_RETRY)
            return RunResult(mode, "material_unavailable", EXIT_RETRY)
        except StreamError as exc:
            return self._stream_failure(mode, exc)
        except MaterialRejected:
            return RunResult(mode, "material_rejected", EXIT_CONFIG)
        except (MaterialUnavailable, OSError):
            return RunResult(mode, "material_unavailable", EXIT_RETRY, report, advanced)
        except RoutingMismatch:
            raise
        except VolumeError:
            return RunResult(mode, "volume_error", EXIT_CONFIG, report)
        except ServiceUnavailable:
            return RunResult(mode, "storage_unavailable", EXIT_RETRY, report)
