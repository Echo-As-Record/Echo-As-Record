"""dev0-3 在线任务的终态。只在通过核验的尝试上发布或打回，不派发、不重试。"""

import unicodedata
from collections.abc import Callable
from typing import Literal
from uuid import UUID

from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..database import Database
from ..http.errors import NOT_FOUND, ApiError
from .coverage import Coverage, PartialSummary
from .live_tasks import Attempt, LiveRun
from .staging import Candidates
from .tasks import Task, TaskFields
from .worker import publish


class Rejection(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True
    )
    reason: str = Field(pattern=r"^[a-z][a-z0-9]*([_-][a-z0-9]+)*$", max_length=64)
    message: str = Field(min_length=1, max_length=256)

    @field_validator("message")
    @classmethod
    def single_line(cls, value: str) -> str:
        if not value.strip() or any(
            unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value
        ):
            raise ValueError("expected a public single-line explanation")
        return value


class RejectedTask(TaskFields):
    """打回分支不带结果和失败原因，也不返回内部运行资格。"""

    status: Literal["rejected"]
    attempts: int = Field(ge=1)
    result_count: None
    failure: None
    rejection: Rejection


class PartialTask[T: PartialSummary](TaskFields):
    status: Literal["partial"]
    attempts: int = Field(ge=1)
    result_count: int = Field(ge=0, description="原子发布的记录数，可以为零")
    failure: None
    partial: T


TaskDetail = Task | RejectedTask | PartialTask[Coverage]


def history(db: Database, user_id: int, task_id: UUID) -> TaskDetail:
    # 历史不要求模块在线，不能用安装记录或当前提供者决定可读性。
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM processing_tasks WHERE user_id=%s AND id=%s",
            (user_id, task_id),
        ).fetchone()
    if not row:
        raise ApiError(NOT_FOUND)
    return project_task(row)


def project_task(row: DictRow) -> TaskDetail:
    if row["status"] == "partial":
        return PartialTask[Coverage].model_validate(row | {"partial": row["coverage"]})
    return project_standard(row)


def project_standard(row: DictRow) -> Task | RejectedTask:
    if row["status"] == "rejected":
        return RejectedTask.model_validate(
            row
            | {
                "rejection": {
                    "reason": row["rejection_reason"],
                    "message": row["rejection_message"],
                }
            }
        )
    return Task.model_validate(row)


def reject(
    db: Database,
    run: LiveRun,
    attempt: Attempt,
    refusal: Rejection,
    *,
    current: Callable[[], bool],
    staged: Candidates | None = None,
) -> bool:
    """调用方已确认回调实例和本次执行句柄。打回不要求读完整件，也不接受候选记录。"""
    if staged is not None and staged.claim_id != attempt.claim_id:
        raise ValueError("wrong attempt for staged data")
    try:
        with db.connect() as conn:
            if not run.lock_attempt(conn, attempt) or not current():
                return False
            updated = conn.execute(
                """UPDATE processing_tasks SET status='rejected',
                rejection_reason=%s,rejection_message=%s,claim_id=NULL,lease_until=NULL,updated_at=clock_timestamp()
                WHERE user_id=%s AND id=%s AND claim_id=%s AND status='running' AND lease_until>clock_timestamp()""",
                (
                    refusal.reason,
                    refusal.message,
                    attempt.user_id,
                    attempt.task.id,
                    attempt.claim_id,
                ),
            )
            if updated.rowcount != 1 or not run.active() or not current():
                conn.rollback()
                return False
            return True
    finally:
        if staged is not None:
            staged.close()


def complete(
    db: Database,
    run: LiveRun,
    attempt: Attempt,
    rows: Candidates,
    *,
    verified: bool,
    coverage: Coverage | None = None,
    current: Callable[[], bool],
) -> bool:
    """verified 来自 Core 的输入回执核验，不信任提供者自报。成功零条也必须验证。"""
    if rows.claim_id != attempt.claim_id:
        raise ValueError("wrong attempt for staged data")
    try:
        if verified is not True or not current():
            return False
        return publish(
            db,
            attempt,
            rows,
            lambda conn: run.lock_attempt(conn, attempt),
            lambda: run.active() and current(),
            coverage=coverage,
        )
    finally:
        rows.close()
