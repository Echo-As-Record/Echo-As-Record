"""eupho.task_context 4.1：单次执行句柄、运行绑定与固定期限。"""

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
from .context import Transfer, blocking
from .coverage import Coverage
from .live_tasks import Attempt, LiveRun
from .outcomes import Rejection, complete, reject
from .registry import MAX_ATTEMPT
from .staging import Candidates
from .worker import validate_record


class LiveContext(Transfer[Attempt]):
    def __init__(self, lane: LiveLane, attempt: Attempt, raw: RawData):
        super().__init__(
            lane.db, lane.link, attempt, lane.entry.binding.id, raw, lane.run.processor
        )
        self.lane = lane
        self.refusal: Rejection | None = None
        self.coverage: Coverage | None = None
        self.still_valid = check_on_loop(self.current)

    def current(self) -> bool:
        return self.lane.active is self and self.lane.current() and super().current()

    def authorized(self) -> bool:
        with self.db.connect() as conn:
            return self.lane.run.lock_attempt(conn, self.claim) is not None

    def rejection(self, args: Frame) -> Frame:
        try:
            self.refusal = Rejection.model_validate(
                {k: v for k, v in args.items() if k != "handle"}
            )
        except ValueError:
            self.abort("invalid-result")
            raise Rejected("invalid-result") from None
        self._close_pipe()
        self.done.set()
        return {"received": True}

    def start_arguments(self) -> Frame:
        args = super().start_arguments()
        if self.claim.settings is not None:
            args["settings"] = self.claim.settings
        return args

    def measure(self, record: Frame) -> int:
        # 不按每条候选重新查库。最终事务仍会重查原尝试和登记格式。
        _, text = validate_record(
            self.lane.run.processor, record, self.lane.formats.__getitem__
        )
        return len(text.encode())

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
        # Transfer.validate 已核对实际读完的字节数、摘要，并封存完整序列。
        return complete(
            self.db,
            self.lane.run,
            self.claim,
            self.rows,
            verified=self.verified,
            coverage=self.coverage,
            current=self.still_valid,
        )

    def validate(self, args: Frame) -> Candidates:
        if "coverage" in args:
            self.coverage = Coverage.model_validate(args["coverage"])
            self.coverage.check_source(self.raw)
            args = {k: v for k, v in args.items() if k != "coverage"}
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
        self.formats = {
            f.name: (f.definition, f.template) for f in entry.description.formats
        }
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
        # 只可结束自己这次仍未结束的领取。已有终态时不改写。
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
            attempt = LiveContext(self, claim, raw)
            attempt.deadline = deadline
            self.active = attempt
            try:
                with ExitStack() as stack:
                    stream = await blocking(
                        lambda: stack.enter_context(verified_file(self.db, raw))
                    )
                    await attempt.ensure_active()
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
