"""dev0-2 的收件与领取。只在单一 Core 写者下使用，不保存宿主绑定或安装身份。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from threading import Event
from uuid import UUID, uuid7

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.rows import DictRow

from ..database import Database
from ..modules.settings import SettingsSchema, Values, snapshot
from ..raw_data.models import RawData
from . import grants
from .capabilities import DescribedProcessor
from .registry import MAX_ATTEMPT, RETIRED, Processor
from .tasks import Task
from .worker import ClaimedTask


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
        conn.execute("""ALTER TABLE processing_tasks
            DROP CONSTRAINT processing_tasks_status_check,
            ADD COLUMN rejection_reason text,
            ADD COLUMN rejection_message text,
            ADD CONSTRAINT processing_tasks_status_check CHECK
                (status IN ('queued','running','succeeded','failed','cancelled','rejected')),
            ADD CONSTRAINT processing_tasks_rejection_check CHECK (
                (status='rejected') = (rejection_reason IS NOT NULL) AND
                (status='rejected') = (rejection_message IS NOT NULL) AND
                (status<>'rejected' OR (run_id IS NOT NULL AND attempts>0
                    AND length(rejection_reason) BETWEEN 1 AND 64
                    AND length(rejection_message) BETWEEN 1 AND 256)))""")
        conn.execute("""CREATE INDEX processing_live_queue ON processing_tasks(run_id,created_at,id)
            WHERE run_id IS NOT NULL AND status IN ('queued','running')""")


@dataclass(frozen=True)
class Attempt(ClaimedTask):
    run_id: UUID
    settings: Values | None = field(default=None, repr=False)


def _interrupt(conn: Connection[DictRow], run_id: UUID | None) -> int:
    return conn.execute(
        """WITH pending AS MATERIALIZED (
            SELECT user_id,id FROM processing_tasks WHERE run_id IS NOT NULL
            AND (%s::uuid IS NULL OR run_id=%s) AND status IN ('queued','running')
            ORDER BY user_id,id FOR UPDATE)
        UPDATE processing_tasks t SET
        status=CASE WHEN status='queued' THEN 'cancelled' ELSE 'failed' END,
        failure=CASE WHEN status='running' THEN 'interrupted' END,
        claim_id=NULL,lease_until=NULL,updated_at=clock_timestamp()
        FROM pending WHERE t.user_id=pending.user_id AND t.id=pending.id""",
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
    settings_schema: SettingsSchema | None = field(default=None, repr=False)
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
            or binding.provider == "eupho.core.main"
        ):
            raise ValueError("invalid provider")
        return cls(
            Processor(
                binding.provider,
                binding.provider_version,
                admitted.description.spec.model_copy(deep=True),
            ),
            current,
            admitted.description.settings.model_copy(deep=True)
            if admitted.description.settings is not None
            else None,
        )

    def active(self) -> bool:
        # 一旦观察到失效，不允许同 ID、同版本的后继者复活本轮。
        if self._closed.is_set():
            return False
        if not self.current():
            self._closed.set()
        return not self._closed.is_set()

    def enter(self, conn: Connection[DictRow]) -> bool:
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
        if not self.processor.matches(raw) or not self.enter(conn):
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

    def lock_attempt(
        self, conn: Connection[DictRow], attempt: Attempt
    ) -> Processor | None:
        """核验本次领取的原件、账号、绑定、授权快照和固定期限。"""
        if (
            attempt.run_id != self.id
            or attempt.task.processor != self.processor.id
            or attempt.task.processor_version != self.processor.version
            or not self.enter(conn)
        ):
            return None
        # 领取时冻结的授权只覆盖这次尝试和这一份原件。不能按可变的当前授权追溯撤销。
        live = conn.execute(
            """SELECT 1 FROM processing_tasks WHERE user_id=%s AND id=%s AND run_id=%s
            AND raw_data_id=%s AND processor=%s AND processor_version=%s AND policy_revision=%s
            AND status='running' AND claim_id=%s AND EXISTS (
                SELECT 1 FROM raw_data r WHERE r.user_id=processing_tasks.user_id AND r.id=processing_tasks.raw_data_id
            ) FOR UPDATE""",
            (
                attempt.user_id,
                attempt.task.id,
                self.id,
                attempt.task.raw_data_id,
                self.processor.id,
                self.processor.version,
                attempt.policy_revision,
                attempt.claim_id,
            ),
        ).fetchone()
        # FOR UPDATE 可能等待未改写行的事务，WHERE 在等待前已求值。
        # 取得锁后再读取数据库时钟，不能让刚过期的尝试继续读件。
        if not live or not self.active():
            return None
        fresh = conn.execute(
            "SELECT 1 FROM processing_tasks WHERE user_id=%s AND id=%s AND lease_until>clock_timestamp()",
            (attempt.user_id, attempt.task.id),
        ).fetchone()
        return self.processor if fresh else None

    def claim(self, db: Database) -> Attempt | None:
        with db.connect() as conn:
            if not self.enter(conn):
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
            # 固定截止时间；整个执行期内不再续写。
            claim_id = uuid7()
            claimed = conn.execute(
                """UPDATE processing_tasks SET status='running', claim_id=%s,
                lease_until=clock_timestamp()+%s * interval '1 second', updated_at=clock_timestamp(),attempts=attempts+1
                WHERE user_id=%s AND id=%s AND run_id=%s AND status='queued' AND policy_revision=%s RETURNING *""",
                (claim_id, MAX_ATTEMPT, raw.user_id, task_id, self.id, revision),
            ).fetchone()
            if not claimed:
                return None
            # 领取（包括显式重试）时读一次已提交设置，不在入队时冻结，也不持有设置行锁。
            settings = snapshot(
                conn, raw.user_id, self.processor.id, self.settings_schema
            )
            if not self.active():
                conn.rollback()
                return None
            return Attempt(
                raw.user_id,
                Task.model_validate(claimed),
                claim_id,
                revision,
                self.id,
                settings,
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
