"""ear.task_context 2.0：单次票据、绑定与授权共同决定输入和结果资格。"""

import time
from collections.abc import Callable
from contextlib import ExitStack

from src.tenon_rpc import Frame, Link, Rejected

from ..database import Database
from ..http.errors import ApiError
from ..raw_data.models import RawData
from ..raw_data.storage import verified_file
from .capabilities import DescribedProcessor
from .consents import check_on_loop
from .context import MAX_ATTEMPT, Transfer, blocking
from .live_tasks import Attempt, LiveRun
from .outcomes import Rejection, complete, reject
from .staging import Candidates, Rows
from .worker import validated_rows


class LiveContext(Transfer[Attempt]):
    def __init__(self, lane: LiveLane, attempt: Attempt, raw: RawData):
        super().__init__(
            lane.db, lane.link, attempt, lane.entry.binding.id, raw, lane.run.processor
        )
        self.lane = lane
        self.can_stage = True
        self.refusal: Rejection | None = None
        self.still_valid = check_on_loop(self.current)

    def supports(self, version: str) -> bool:
        return version == "2.0"

    def current(self) -> bool:
        return self.lane.active is self and self.lane.current() and super().current()

    def authorized(self, proof: str | None) -> bool:
        with self.db.connect() as conn:
            return (
                proof is None
                and self.lane.run.lock_attempt(conn, self.claim) is not None
            )

    async def accept(self, args: Frame, instance: str) -> Frame:
        # Transfer 已校验实际 caller.module、未使用的本次票据和目标绑定。
        if set(args) != {"ticket"}:
            raise Rejected()
        await self.check()
        return self.metadata()

    def rejection(self, args: Frame) -> Frame:
        try:
            self.refusal = Rejection.model_validate(
                {k: v for k, v in args.items() if k != "handle"}
            )
        except ValueError:
            self.abort("invalid-result")
            raise Rejected("invalid-result") from None
        self.window = None
        self.done.set()
        return {"received": True}

    def validate_rows(self, rows: Rows) -> int:
        with self.db.connect() as conn:
            processor = self.lane.run.lock_attempt(conn, self.claim)
            if processor is None:
                raise PermissionError("inactive attempt")
            return sum(
                len(text.encode()) for _, text in validated_rows(conn, processor, rows)
            )

    async def heartbeat(self) -> bool:
        return await blocking(self._renew)

    def _renew(self) -> bool:
        with self.db.connect() as conn:
            if (
                not self.lane.run.lock_attempt(conn, self.claim)
                or not self.still_valid()
            ):
                return False
            seconds = min(60.0, self.deadline - time.monotonic())
            if seconds <= 0:
                return False
            changed = conn.execute(
                """UPDATE processing_tasks SET lease_until=statement_timestamp()+%s * interval '1 second'
                WHERE user_id=%s AND id=%s AND claim_id=%s AND status='running' AND lease_until>clock_timestamp()""",
                (seconds, self.claim.user_id, self.claim.task.id, self.claim.claim_id),
            )
            if changed.rowcount != 1 or not self.still_valid():
                conn.rollback()
                return False
            return True

    def commit(self) -> bool:
        if self.refusal is not None:
            return reject(
                self.db,
                self.lane.run,
                self.claim,
                self.refusal,
                current=self.still_valid,
                staged=self.staged,
            )
        if self.rows is None:
            return False
        # Transfer.validate 已核对实际读完的字节数、摘要和最后一块回执。
        return complete(
            self.db,
            self.lane.run,
            self.claim,
            self.rows,
            verified=self.verified,
            current=self.still_valid,
        )

    def validate(self, args: Frame) -> Rows | Candidates:
        result = super().validate(args)
        self.verified = True
        return result


class LiveLane:
    """一个已准入的提供者，最多一个在途尝试。数据库回调不能自行改选绑定。"""

    def __init__(
        self,
        db: Database,
        link: Link,
        entry: DescribedProcessor,
        current: Callable[[], bool],
    ):
        self.db = db
        self.link = link
        self.entry = entry
        self.current = current
        self.run = LiveRun.start(entry, check_on_loop(current))
        self.active: LiveContext | None = None

    def source(self, claim: Attempt) -> RawData:
        with self.db.connect() as conn:
            if not self.run.lock_attempt(conn, claim):
                raise Rejected("interrupted")
            row = conn.execute(
                "SELECT * FROM raw_data WHERE user_id=%s AND id=%s",
                (claim.user_id, claim.task.raw_data_id),
            ).fetchone()
            if not row:
                raise Rejected("source-unavailable")
            return RawData.model_validate(row)

    def fail(self, claim: Attempt, reason: str) -> None:
        # 只可结束自己这次仍未结束的领取。撤权或其他终态已提交时不改写。
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE processing_tasks SET status='failed',failure=%s,claim_id=NULL,
                lease_until=NULL,updated_at=clock_timestamp() WHERE user_id=%s AND id=%s
                AND run_id=%s AND status='running' AND claim_id=%s""",
                (reason, claim.user_id, claim.task.id, self.run.id, claim.claim_id),
            )

    async def dispatch(self, claim: Attempt) -> None:
        deadline = time.monotonic() + MAX_ATTEMPT
        if self.active is not None or claim.run_id != self.run.id:
            raise RuntimeError("wrong task lane")
        try:
            raw = await blocking(lambda: self.source(claim))
            if raw.file_size_bytes > self.db.max_upload_bytes:
                raise Rejected("input-too-large")
            attempt = LiveContext(self, claim, raw)
            attempt.deadline = deadline
            self.active = attempt
            try:
                with ExitStack() as stack:
                    stream = await blocking(
                        lambda: stack.enter_context(verified_file(self.db, raw))
                    )
                    await attempt.check()
                    await attempt.transfer(stream)
                if attempt.failure:
                    raise Rejected(attempt.failure)
                if not attempt.current() or not await blocking(attempt.commit):
                    raise Rejected("interrupted")
            finally:
                self.active = None
                await attempt.close()
        except Rejected as exc:
            reason = (
                exc.kind
                if exc.kind
                in {
                    "processor-failed",
                    "invalid-input",
                    "invalid-result",
                    "source-unavailable",
                    "input-too-large",
                }
                else "interrupted"
            )
        except ValueError, TypeError, LookupError, RecursionError, OverflowError:
            reason = "invalid-result"
        except OSError, ApiError:
            reason = "source-unavailable"
        else:
            return
        await blocking(lambda: self.fail(claim, reason))
