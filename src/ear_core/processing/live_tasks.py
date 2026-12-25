"""dev0-2 的收件与领取。只在单一 Core 写者下使用，不保存宿主绑定或安装身份。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from threading import Event
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow

from ..database import Database
from ..raw_data.models import RawData
from . import grants
from .capabilities import DescribedProcessor
from .registry import RETIRED, Processor
from .tasks import Task


def migrate_live_tasks(conn: Connection[DictRow]) -> None:
    """只供停写后的完整升级事务调用，接在处理器授权步骤后。"""
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise ValueError("task migration requires an outer transaction")
    with conn.transaction():
        conn.execute(
            "LOCK TABLE ear_instance,processor_access,processing_tasks IN ACCESS EXCLUSIVE MODE NOWAIT"
        )
        if conn.execute(
            "SELECT schema_version FROM ear_instance WHERE singleton AND current_setting('transaction_isolation')='read committed'"
        ).fetchone() != {"schema_version": 4}:
            raise ValueError("unexpected schema version")
        conn.execute("SELECT approved_inputs FROM processor_access LIMIT 0")
        if conn.execute(
            "SELECT 1 FROM processing_tasks WHERE status IN ('queued','running') LIMIT 1"
        ).fetchone():
            raise ValueError("unfinished work before task migration")
        # 只标记新通道的任务；不为旧历史推断运行批次，也不向客户端交付此列。
        conn.execute("ALTER TABLE processing_tasks ADD COLUMN run_id uuid")
        conn.execute("""CREATE INDEX processing_live_queue ON processing_tasks(run_id,created_at,id)
            WHERE run_id IS NOT NULL AND status IN ('queued','running')""")


@dataclass(frozen=True)
class Attempt:
    user_id: int
    task: Task
    claim_id: UUID
    policy_revision: UUID
    run_id: UUID


def _interrupt(conn: Connection[DictRow], run_id: UUID | None) -> int:
    return conn.execute(
        """UPDATE processing_tasks SET
        status=CASE WHEN status='queued' THEN 'cancelled' ELSE 'failed' END,
        failure=CASE WHEN status='running' THEN 'interrupted' END,
        claim_id=NULL,lease_until=NULL,updated_at=clock_timestamp()
        WHERE run_id IS NOT NULL AND (%s::uuid IS NULL OR run_id=%s) AND status IN ('queued','running')""",
        (run_id, run_id),
    ).rowcount


def recover_interrupted(db: Database) -> int:
    """旧写者已退出、尚未打开收件入口时调用一次。绝不领取或重排。"""
    with db.connect() as conn:
        return _interrupt(conn, None)


@dataclass(frozen=True)
class LiveRun:
    """一次准入只对应一个对象。同模块、同版本重新绑定也不能复用。"""

    processor: Processor
    current: Callable[[], bool]
    id: UUID = field(default_factory=uuid7, init=False)
    _closed: Event = field(default_factory=Event, init=False)

    @classmethod
    def start(
        cls, admitted: DescribedProcessor, current: Callable[[], bool]
    ) -> LiveRun:
        binding = admitted.binding
        if (
            not binding.provider_version
            or binding.provider in RETIRED
            or binding.provider == "ear.core.main"
        ):
            raise ValueError("invalid provider")
        return cls(
            Processor(
                binding.provider,
                binding.provider_version,
                admitted.description.spec.model_copy(deep=True),
            ),
            current,
        )

    def active(self) -> bool:
        # 一旦观察到失效，不允许同 ID、同版本的后继者复活本轮。
        if self._closed.is_set():
            return False
        if not self.current():
            self._closed.set()
        return not self._closed.is_set()

    def _enter(self, conn: Connection[DictRow]) -> bool:
        if not self.active():
            return False
        # 与失联清理互斥，覆盖 INSERT 已执行但收件事务尚未提交的窗口。
        conn.execute(
            "SELECT pg_advisory_xact_lock_shared(hashtext('ear.run'),hashtext(%s))",
            (str(self.id),),
        )
        return self.active()

    def retire(self, db: Database) -> int:
        self._closed.set()
        with db.connect() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('ear.run'),hashtext(%s))",
                (str(self.id),),
            )
            return _interrupt(conn, self.id)

    def _policy(self, conn: Connection[DictRow], raw: RawData) -> UUID | None:
        if not self.processor.matches(raw):
            return None
        policy = conn.execute(
            """SELECT enabled,policy_revision,approved_inputs FROM processor_access
            WHERE user_id=%s AND processor=%s FOR SHARE""",
            (raw.user_id, self.processor.id),
        ).fetchone()
        if (
            not policy
            or not policy["enabled"]
            or not grants.permits(grants.decode(policy["approved_inputs"]), raw)
        ):
            return None
        return policy["policy_revision"]

    def enqueue(self, conn: Connection[DictRow], raw: RawData) -> None:
        if not self.processor.matches(raw) or not self._enter(conn):
            return
        revision = self._policy(conn, raw)
        if revision is None or not self.active():
            return
        conn.execute(
            """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                raw.user_id,
                uuid7(),
                raw.id,
                self.processor.id,
                self.processor.version,
                revision,
                self.id,
            ),
        )

    def claim(self, db: Database) -> Attempt | None:
        with db.connect() as conn:
            if not self._enter(conn):
                return None
            # 与撤权一致：先锁策略，再尝试锁任务。并发领取失败由调度器下一轮重查。
            row = conn.execute(
                """SELECT t.id AS task_id,t.policy_revision,r.* FROM processing_tasks t
                JOIN raw_data r ON r.user_id=t.user_id AND r.id=t.raw_data_id
                WHERE t.run_id=%s AND t.status='queued' AND t.processor=%s AND t.processor_version=%s
                ORDER BY t.created_at,t.id LIMIT 1""",
                (self.id, self.processor.id, self.processor.version),
            ).fetchone()
            if not row:
                return None
            task_id = row.pop("task_id")
            expected = row.pop("policy_revision")
            raw = RawData.model_validate(row)
            revision = self._policy(conn, raw)
            if revision is None or revision != expected:
                conn.execute(
                    """UPDATE processing_tasks SET status='cancelled',updated_at=clock_timestamp()
                    WHERE user_id=%s AND id=%s AND run_id=%s AND status='queued'""",
                    (raw.user_id, task_id, self.id),
                )
                return None
            claim_id = uuid7()
            claimed = conn.execute(
                """UPDATE processing_tasks SET status='running', claim_id=%s,
                lease_until=clock_timestamp()+interval '60 seconds', updated_at=clock_timestamp(),attempts=attempts+1
                WHERE user_id=%s AND id=%s AND run_id=%s AND status='queued' AND policy_revision=%s RETURNING *""",
                (claim_id, raw.user_id, task_id, self.id, revision),
            ).fetchone()
            if not claimed or not self.active():
                conn.rollback()
                return None
            return Attempt(
                raw.user_id, Task.model_validate(claimed), claim_id, revision, self.id
            )


def schedule(runs: Iterable[LiveRun]) -> Callable[[Connection[DictRow], RawData], None]:
    """每次收件冻结一次候选集合。只能减少，不能补入上传期间才出现的提供者。"""
    targets = sorted(
        (run for run in runs if run.active()), key=lambda r: r.processor.id
    )
    if len({r.processor.id for r in targets}) != len(targets):
        raise ValueError("ambiguous processor run")

    def enqueue(conn: Connection[DictRow], raw: RawData) -> None:
        for run in targets:
            run.enqueue(conn, raw)

    return enqueue
