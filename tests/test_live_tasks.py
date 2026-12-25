"""dev0-2 的首次收件、绑定换代和故障恢复，只在独立 PostgreSQL 中运行。"""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid7

from psycopg import Connection, errors
from psycopg.rows import DictRow
from tenon_sdk import Binding

from src.ear_core.processing.capabilities import DescribedProcessor, parse_description
from src.ear_core.processing.consent_migration import migrate_processor_grants
from src.ear_core.processing.live_tasks import (
    LiveRun,
    migrate_live_tasks,
    recover_interrupted,
    schedule,
)
from src.ear_core.raw_data.models import Capture, RawData
from src.ear_core.raw_data.storage import save
from tests.support import DatabaseTest
from tests.test_raw_api import SAMPLE, capture

NAME = "lab.meter.main"
OTHER = "lab.counter.main"


def process(name: str = NAME) -> DescribedProcessor:
    return DescribedProcessor(
        Binding(str(uuid7()), name, "1.0", "2.0.0"),
        parse_description(
            {
                "inputs": [{"type": "imu"}, {"type": "imu", "unformatted": True}],
                "outputs": [{"type": "measure", "evidence": "computed"}],
                "formats": [],
            }
        ),
    )


def raw(**changes: object) -> Capture:
    return Capture.model_validate(capture(SAMPLE) | changes)


class LiveQueueTest(DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        with self.db.connect() as conn:
            migrate_processor_grants(conn)
            migrate_live_tasks(conn)
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES ('alpha','a','fixture'),('beta','b','fixture')"
            )
            for name in (NAME, OTHER):
                conn.execute(
                    """INSERT INTO processor_access(user_id,processor,enabled,policy_revision,approved_inputs)
                    VALUES (1,%s,true,%s,ARRAY['imu|-|text/csv'])""",
                    (name, uuid7()),
                )
        self.available = Event()
        self.available.set()
        self.run1 = LiveRun.start(process(), self.available.is_set)

    def put(self, data: Capture, *runs: LiveRun, user: int = 1) -> bool:
        return save(self.db, user, data, BytesIO(SAMPLE), on_create=schedule(runs))[1]

    def tasks(self) -> list[DictRow]:
        with self.db.connect() as conn:
            return conn.execute(
                "SELECT * FROM processing_tasks ORDER BY created_at,id"
            ).fetchall()

    def test_only_new_eligible_uploads_and_no_replay(self) -> None:
        offline = raw()
        self.assertTrue(self.put(offline))
        self.assertFalse(self.put(offline, self.run1))
        self.assertTrue(self.put(raw(), self.run1, user=2))
        self.assertTrue(self.put(raw(type="audio"), self.run1))
        self.assertTrue(self.put(raw(format="lab.imu.v1"), self.run1))
        self.assertTrue(self.put(raw(media_type="text/plain"), self.run1))
        self.assertEqual(self.tasks(), [])
        data = raw()
        self.assertTrue(self.put(data, self.run1))
        self.assertFalse(self.put(data, self.run1))
        (queued,) = self.tasks()
        self.assertEqual(queued["raw_data_id"], data.id)
        self.assertEqual(queued["processor_version"], "2.0.0")
        self.assertEqual(queued["status"], "queued")
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) AS n FROM records WHERE type='base'"
                ).fetchone(),
                {"n": 6},
            )

    def test_replacement_cannot_claim_or_cancel_other_runs(self) -> None:
        other = LiveRun.start(process(OTHER), lambda: True)
        self.put(raw(), self.run1, other)
        self.put(raw(), self.run1)
        claim = self.run1.claim(self.db)
        assert claim is not None
        self.assertNotIn("run_id", claim.task.model_dump())
        self.available.clear()
        new = LiveRun.start(process(), lambda: True)
        self.assertIsNone(new.claim(self.db))
        self.assertIsNone(self.run1.claim(self.db))
        self.available.set()
        self.assertFalse(self.run1.active())
        self.put(raw(), new)
        self.assertEqual(self.run1.retire(self.db), 2)
        self.assertEqual(self.run1.retire(self.db), 0)
        self.available.set()
        self.assertFalse(self.run1.active())
        previous = [t for t in self.tasks() if t["run_id"] == self.run1.id]
        self.assertEqual(
            [(r["status"], r["failure"]) for r in previous],
            [("failed", "interrupted"), ("cancelled", None)],
        )
        self.assertTrue(
            all(not t["claim_id"] and not t["lease_until"] for t in previous)
        )
        self.assertIsNotNone(other.claim(self.db))
        self.assertIsNotNone(new.claim(self.db))

    def test_claim_rechecks_authorization_and_excludes_competitors(self) -> None:
        self.put(raw(), self.run1)
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processor_access SET policy_revision=%s WHERE processor=%s",
                (uuid7(), NAME),
            )
        self.assertIsNone(self.run1.claim(self.db))
        self.assertEqual(self.tasks()[0]["status"], "cancelled")
        self.put(raw(), self.run1)
        start = Barrier(2, timeout=5)

        def claim(_: int) -> bool:
            start.wait()
            return self.run1.claim(self.db) is not None

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(claim, [1, 2])), 1)
        self.assertEqual(self.tasks()[-1]["attempts"], 1)

    def test_concurrent_upload_and_disconnect_do_not_leave_orphan(self) -> None:
        data = raw()
        queued = Event()
        release = Event()

        def before_commit(conn: Connection[DictRow], record: RawData) -> None:
            self.run1.enqueue(conn, record)
            queued.set()
            if not release.wait(5):
                raise RuntimeError("upload gate timed out")

        with ThreadPoolExecutor(max_workers=2) as pool:
            upload = pool.submit(
                save, self.db, 1, data, BytesIO(SAMPLE), on_create=before_commit
            )
            try:
                self.assertTrue(queued.wait(3))
                cleanup = pool.submit(self.run1.retire, self.db)
                end = monotonic() + 2
                while self.run1.active():
                    self.assertLess(monotonic(), end)
                    sleep(0.01)
                self.assertFalse(cleanup.done())
            finally:
                release.set()
            self.assertTrue(upload.result()[1])
            self.assertEqual(cleanup.result(), 1)
        self.assertEqual(self.tasks()[0]["status"], "cancelled")
        self.assertFalse(self.put(data, LiveRun.start(process(), lambda: True)))
        self.assertEqual(len(self.tasks()), 1)

    def test_interrupted_restart_leaves_terminal_results_untouched(self) -> None:
        for _ in range(3):
            self.put(raw(), self.run1)
        self.assertIsNotNone(self.run1.claim(self.db))
        with self.db.connect() as conn:
            conn.execute(
                "UPDATE processing_tasks SET status='succeeded',result_count=0 WHERE id=%s",
                (self.tasks()[-1]["id"],),
            )
        before = self.tasks()[-1]
        self.assertEqual(recover_interrupted(self.db), 2)
        self.assertEqual(recover_interrupted(self.db), 0)
        self.assertEqual(self.tasks()[-1], before)
        self.assertEqual(
            [r["status"] for r in self.tasks()], ["failed", "cancelled", "succeeded"]
        )

    def test_expired_snapshot_never_retargets_during_upload(self) -> None:
        frozen = schedule([self.run1])
        self.run1.retire(self.db)
        new = LiveRun.start(process(), lambda: True)
        data = raw()
        self.assertTrue(save(self.db, 1, data, BytesIO(SAMPLE), on_create=frozen)[1])
        self.assertFalse(self.put(data, new))
        self.assertEqual(self.tasks(), [])
        with self.assertRaises(ValueError):
            schedule([new, LiveRun.start(process(), lambda: True)])

    def test_failed_upload_rolls_back_every_processor_and_base_record(self) -> None:
        def abort(conn: Connection[DictRow], record: RawData) -> None:
            schedule([self.run1, LiveRun.start(process(OTHER), lambda: True)])(
                conn, record
            )
            raise RuntimeError("simulated write failure")

        source = raw()
        with self.assertRaisesRegex(RuntimeError, "simulated"):
            save(self.db, 1, source, BytesIO(SAMPLE), on_create=abort)
        with self.db.connect() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM raw_data").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM records").fetchone())
        self.assertEqual(self.tasks(), [])
        self.assertTrue(self.put(source, self.run1))
        self.assertEqual(len(self.tasks()), 1)


class LiveTaskMigrationTest(DatabaseTest):
    def test_migration_order_and_rollback(self) -> None:
        with self.db.connect() as conn:
            with self.assertRaises(errors.UndefinedColumn):
                migrate_live_tasks(conn)
            migrate_processor_grants(conn)
            migrate_live_tasks(conn)
            conn.rollback()
            with self.assertRaisesRegex(ValueError, "outer transaction"):
                migrate_live_tasks(conn)
        with self.db.connect() as conn:
            migrate_processor_grants(conn)
            migrate_live_tasks(conn)
            with self.assertRaises(errors.DuplicateColumn):
                migrate_live_tasks(conn)
            self.assertEqual(
                conn.execute("SELECT schema_version FROM ear_instance").fetchone(),
                {"schema_version": 4},
            )
