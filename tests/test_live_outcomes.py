"""隔离验收在线尝试的原子终态，不生成真实原件或执行外部模型。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from threading import Barrier
from time import monotonic, sleep
from unittest import TestCase
from uuid import uuid7

from src.ear_core.http.errors import NOT_FOUND, ApiError
from src.ear_core.processing.consent_migration import migrate_processor_grants
from src.ear_core.processing.live_tasks import (
    Attempt,
    LiveRun,
    migrate_live_tasks,
    recover_interrupted,
    schedule,
)
from src.ear_core.processing.outcomes import (
    RejectedTask,
    Rejection,
    complete,
    history,
    reject,
)
from src.ear_core.processing.staging import Candidates
from src.ear_core.raw_data.storage import save
from src.tenon_rpc import Frame
from tests import support
from tests.test_live_tasks import NAME, process, raw
from tests.test_raw_api import SAMPLE

REFUSAL = Rejection(reason="unsupported-layout", message="暂不支持这种采样布局。")
ROW: Frame = {
    "type": "measure",
    "started_at": "2026-12-17T10:00:00Z",
    "ended_at": None,
    "evidence": "computed",
    "content": "合成计数",
}


def current() -> bool:
    return True


class RejectionTest(TestCase):
    def test_stable_code_plain_message_only(self) -> None:
        self.assertEqual(Rejection.model_validate(REFUSAL.model_dump()), REFUSAL)
        for reason in ("", "InternalError", "-missing", "a..b", "a--b", "a" * 65, 3):
            with self.assertRaises(ValueError):
                Rejection.model_validate({"reason": reason, "message": "无适用输入"})
        for msg in (
            "",
            "  ",
            "a\nb",
            "a\x00b",
            "a\u202eb",
            "a\u2028b",
            "长" * 257,
            True,
        ):
            with self.assertRaises(ValueError):
                Rejection.model_validate({"reason": "unsupported", "message": msg})
        for extra in ("records", "data", "user_id", "failure", "retry"):
            with self.assertRaises(ValueError):
                Rejection.model_validate(REFUSAL.model_dump() | {extra: True})


class OutcomeTest(support.DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        with self.db.connect() as conn:
            migrate_processor_grants(conn)
            migrate_live_tasks(conn)
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES ('alpha','a','fixture')"
            )
            conn.execute(
                """INSERT INTO processor_access(user_id,processor,enabled,policy_revision,approved_inputs)
                VALUES(1,%s,true,%s,ARRAY['imu|*|*'])""",
                (NAME, uuid7()),
            )
        self.target = LiveRun.start(process(), current)

    def attempt(self) -> Attempt:
        save(self.db, 1, raw(), BytesIO(SAMPLE), on_create=schedule([self.target]))
        attempt = self.target.claim(self.db)
        assert attempt is not None
        return attempt

    def state(self, attempt: Attempt) -> Frame:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT status,result_count,failure,rejection_reason,rejection_message,claim_id,lease_until,
                (SELECT count(*) FROM records WHERE processing_id=t.id) AS published FROM processing_tasks t WHERE user_id=%s AND id=%s""",
                (attempt.user_id, attempt.task.id),
            ).fetchone()
        assert row is not None
        return row

    def test_reject_discards_unsealed_stage_and_late_success(self) -> None:
        a = self.attempt()
        staged = Candidates(a.claim_id, self.base)
        staged.append(0, [ROW], lambda rows: len(rows))
        self.assertTrue(
            reject(self.db, self.target, a, REFUSAL, current=current, staged=staged)
        )
        with self.assertRaises(ValueError):
            staged.append(1, [ROW], lambda rows: len(rows))
        self.assertFalse(
            complete(self.db, self.target, a, [ROW], verified=True, current=current)
        )
        self.assertFalse(reject(self.db, self.target, a, REFUSAL, current=current))
        self.assertEqual(self.target.retire(self.db), 0)
        self.assertEqual(recover_interrupted(self.db), 0)
        self.assertEqual(
            self.state(a),
            {
                "status": "rejected",
                "result_count": None,
                "published": 0,
                "failure": None,
                "claim_id": None,
                "lease_until": None,
                "rejection_reason": REFUSAL.reason,
                "rejection_message": REFUSAL.message,
            },
        )

    def test_empty_success_rejection_and_interruption_are_distinct(self) -> None:
        a, b, c = self.attempt(), self.attempt(), self.attempt()
        self.assertFalse(
            complete(self.db, self.target, a, [], verified=False, current=current)
        )
        self.assertTrue(
            complete(self.db, self.target, a, [], verified=True, current=current)
        )
        self.assertTrue(reject(self.db, self.target, b, REFUSAL, current=current))
        self.assertEqual(self.target.retire(self.db), 1)
        self.assertEqual(
            [
                (r["status"], r["result_count"], r["failure"])
                for r in map(self.state, (a, b, c))
            ],
            [
                ("succeeded", 0, None),
                ("rejected", None, None),
                ("failed", None, "interrupted"),
            ],
        )

    def test_claim_identity_expiry_and_withdrawal(self) -> None:
        a = self.attempt()
        for stale in [
            replace(a, claim_id=uuid7()),
            replace(a, policy_revision=uuid7()),
            replace(a, user_id=2),
            replace(a, run_id=uuid7()),
            replace(a, task=a.task.model_copy(update={"raw_data_id": uuid7()})),
        ]:
            self.assertFalse(
                reject(self.db, self.target, stale, REFUSAL, current=current)
            )
            self.assertFalse(
                complete(
                    self.db, self.target, stale, [ROW], verified=True, current=current
                )
            )
        self.assertFalse(
            reject(
                self.db, LiveRun.start(process(), current), a, REFUSAL, current=current
            )
        )
        passes = iter([True, False])
        self.assertFalse(
            reject(self.db, self.target, a, REFUSAL, current=lambda: next(passes))
        )
        with self.db.connect() as conn:
            conn.execute("UPDATE processing_tasks SET lease_until=clock_timestamp()")
        self.assertFalse(reject(self.db, self.target, a, REFUSAL, current=current))
        b = self.attempt()
        with self.db.connect() as conn:
            conn.execute("UPDATE processor_access SET enabled=false")
        self.assertFalse(
            complete(self.db, self.target, b, [ROW], verified=True, current=current)
        )
        self.assertFalse(reject(self.db, self.target, b, REFUSAL, current=current))
        self.assertEqual(self.target.retire(self.db), 2)

    def test_only_one_finalizer_can_win(self) -> None:
        a = self.attempt()
        start = Barrier(2, timeout=5)

        def finish(is_rejection: bool) -> bool:
            start.wait()
            if is_rejection:
                return reject(self.db, self.target, a, REFUSAL, current=current)
            return complete(
                self.db, self.target, a, [ROW], verified=True, current=current
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(finish, [True, False])), 1)
        state = self.state(a)
        self.assertIn(
            (state["status"], state["result_count"], state["published"]),
            [("succeeded", 1, 1), ("rejected", None, 0)],
        )

    def test_failed_last_block_cannot_leave_records(self) -> None:
        a = self.attempt()
        staged = Candidates(a.claim_id, self.base)
        staged.append(0, [ROW], lambda rows: len(rows))
        last = staged.append(1, [ROW | {"type": "undeclared"}], lambda rows: len(rows))
        staged.seal(2, 2, last.receipt)
        with self.assertRaises(ValueError):
            complete(self.db, self.target, a, staged, verified=True, current=current)
        self.assertEqual(self.state(a)["published"], 0)
        self.assertEqual(self.target.retire(self.db), 1)

    def test_owner_history_readable_after_loss_without_leaking_private_keys(
        self,
    ) -> None:
        a = self.attempt()
        self.assertTrue(reject(self.db, self.target, a, REFUSAL, current=current))
        self.target.retire(self.db)
        with self.assertRaises(ApiError) as exc:
            history(self.db, 2, a.task.id)
        self.assertEqual(exc.exception.definition, NOT_FOUND)
        old = history(self.db, 1, a.task.id)
        assert isinstance(old, RejectedTask)
        self.assertEqual(old.rejection, REFUSAL)
        self.assertFalse(
            {"run_id", "user_id", "claim_id", "lease_until", "policy_revision"}
            & set(old.model_dump())
        )

    def test_publication_rechecks_current_after_last_insert(self) -> None:
        a = self.attempt()
        checks = iter([True, True, False])
        self.assertFalse(
            complete(
                self.db,
                self.target,
                a,
                [ROW],
                verified=True,
                current=lambda: next(checks),
            )
        )
        self.assertEqual(self.state(a)["published"], 0)
        self.assertEqual(self.target.retire(self.db), 1)
        old = history(self.db, 1, a.task.id)
        self.assertEqual(old.status, "failed")
        self.assertNotIn("rejection", old.model_dump())

    def test_staged_success_publishes_declared_combination_only_once(self) -> None:
        a = self.attempt()
        staged = Candidates(a.claim_id, self.base)
        staged.append(0, [ROW], lambda rows: len(rows))
        final = staged.append(1, [ROW], lambda rows: len(rows))
        staged.seal(2, 2, final.receipt)
        self.assertTrue(
            complete(self.db, self.target, a, staged, verified=True, current=current)
        )
        self.assertFalse(reject(self.db, self.target, a, REFUSAL, current=current))
        self.assertEqual(self.state(a)["published"], 2)
        self.assertEqual(history(self.db, 1, a.task.id).result_count, 2)

    def test_lease_expires_while_waiting_for_an_unchanged_row(self) -> None:
        attempt = self.attempt()

        def check() -> bool:
            with self.db.connect() as conn:
                return self.target.lock_attempt(conn, attempt) is not None

        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET lease_until=clock_timestamp()+interval '1 second'"
            )
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.db.connect() as locker:
                locker.execute("SELECT id FROM processing_tasks FOR UPDATE")
                blocked = pool.submit(check)
                end = monotonic() + 4
                while not locker.execute("""SELECT 1 FROM pg_stat_activity WHERE datname=current_database()
                    AND wait_event_type='Lock' AND pg_backend_pid()=ANY(pg_blocking_pids(pid))""").fetchone():
                    self.assertLess(monotonic(), end)
                    locker.execute("SELECT pg_stat_clear_snapshot()")
                    sleep(0.01)
                locker.execute(
                    "SELECT pg_sleep(greatest(0,extract(epoch FROM lease_until-clock_timestamp()))) FROM processing_tasks"
                )
            self.assertFalse(blocked.result())
