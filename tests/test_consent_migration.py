"""只在独立 v4 测试库中演练处理器授权步骤，不启动处理器或升级实例。"""

from uuid import UUID, uuid7

import psycopg
from psycopg import Connection, sql
from psycopg.rows import DictRow
from psycopg.types.json import Json, Jsonb

from src.eupho_core.processing.consent_migration import migrate_processor_grants
from src.eupho_core.processing.registry import LEGACY
from tests import v4_fixture

CSV = "imu|-|text/csv"
PROCESSOR = "lab.measure.main"
SPEECH = LEGACY["demo.speech.main"]


def _install(
    conn: Connection[DictRow], name: str, rule: dict[str, object] | None = None
) -> None:
    definition: dict[str, object] = {
        "id": name,
        "role": "processor",
        "version": "0.1.0",
        "name": "测试替身（非识别）",
    }
    if rule is not None:
        definition["version"] = "1.0.0"
        definition["processor"] = {
            "service": "lab.measure",
            "version": "1.0",
            "inputs": [rule],
            "outputs": [{"type": "peak", "evidence": "computed"}],
        }
    conn.execute(
        """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages)
           VALUES(%s,%s,%s,%s,'{}')""",
        (name, uuid7(), uuid7(), Json(definition)),
    )


def _policy(
    conn: Connection[DictRow],
    processor: str,
    user: int = 1,
    *,
    enabled: bool = True,
    scopes: list[str] | None = None,
    confirmed: bool = True,
) -> UUID:
    revision = uuid7()
    conn.execute(
        "INSERT INTO processor_access(user_id,processor,enabled,policy_revision) VALUES (%s,%s,%s,%s)",
        (user, processor, enabled, revision),
    )
    if scopes is not None:
        inserted = conn.execute(
            """INSERT INTO module_access(installation_id,user_id,subject,policy_revision,enabled,permissions,scopes)
               SELECT installation_id,%s,%s,%s,%s,'{}',%s FROM module_installations WHERE id=%s""",
            (user, uuid7(), uuid7(), confirmed, scopes, processor),
        )
        assert inserted.rowcount == 1
    return revision


class ConsentMigrationTest(v4_fixture.V4DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO users(username,display_name,password_hash)
                   SELECT 'account' || n, 'fixture', 'unused' FROM generate_series(1,6) n"""
            )

    def check_migration(
        self, conn: Connection[DictRow], expected: dict[tuple[int, str], list[str]]
    ) -> None:
        before = conn.execute("SELECT * FROM processor_access").fetchall()
        confirmations = conn.execute(
            "SELECT * FROM module_access ORDER BY installation_id,user_id"
        ).fetchall()
        migrate_processor_grants(conn)
        after = conn.execute("SELECT * FROM processor_access").fetchall()
        self.assertEqual(
            {(r["user_id"], r["processor"]) for r in before},
            {(r["user_id"], r["processor"]) for r in after},
        )
        revisions = {r["policy_revision"] for r in after}
        self.assertEqual(len(revisions), len(before))
        self.assertTrue(revisions.isdisjoint(r["policy_revision"] for r in before))
        self.assertTrue(all(revision.version == 7 for revision in revisions))
        self.assertEqual(
            {
                (r["user_id"], r["processor"]): r["approved_inputs"]
                for r in after
                if r["enabled"]
            },
            expected,
        )
        for row in after:
            self.assertEqual(row["enabled"], bool(row["approved_inputs"]))
        self.assertEqual(
            conn.execute(
                "SELECT * FROM module_access ORDER BY installation_id,user_id"
            ).fetchall(),
            confirmations,
        )
        self.assertEqual(
            conn.execute("SELECT schema_version FROM ear_instance").fetchone(),
            {"schema_version": 4},
        )

    def test_expanded_declaration_does_not_grant_new_inputs(self) -> None:
        with self.db.connect() as conn:
            _install(
                conn,
                PROCESSOR,
                {"type": "imu", "unformatted": True, "media_types": ["text/csv"]},
            )
            _policy(conn, PROCESSOR, scopes=[CSV])
            conn.execute(
                """UPDATE module_installations SET app_revision=%s, definition=jsonb_set(
                   definition::jsonb,'{processor,inputs}','[{"type":"imu"}]') WHERE id=%s""",
                (uuid7(), PROCESSOR),
            )
            _policy(conn, PROCESSOR, 2, scopes=["imu|*|*"], enabled=False)
            _policy(conn, PROCESSOR, 3, scopes=[CSV], confirmed=False)
            _policy(conn, PROCESSOR, 4)  # 不能借用另一账号的确认
            _policy(conn, PROCESSOR, 5, scopes=["gps|*|*"])
            _policy(conn, PROCESSOR, 6, scopes=[])
            self.check_migration(conn, {(1, PROCESSOR): [CSV]})

    def test_scope_intersection_combines_independent_constraints(self) -> None:
        with self.db.connect() as conn:
            _install(conn, PROCESSOR, {"type": "imu", "media_types": ["text/csv"]})
            _policy(conn, PROCESSOR, scopes=["imu|-|*", "imu|lab.imu.v1|*", "gps|*|*"])
            self.check_migration(
                conn, {(1, PROCESSOR): [CSV, "imu|lab.imu.v1|text/csv"]}
            )

    def test_original_builtin_uses_frozen_switch_only(self) -> None:
        with self.db.connect() as conn:
            _install(conn, SPEECH.id)
            _policy(conn, SPEECH.id)
            _policy(conn, SPEECH.id, 2, enabled=False)
            _policy(conn, SPEECH.id, 3, scopes=["audio|*|*"])  # 原版不应有确认行
            self.check_migration(
                conn, {(1, SPEECH.id): ["audio|-|audio/mp4", "audio|-|audio/wav"]}
            )

    def test_switched_builtin_cannot_fall_back_to_the_old_switch(self) -> None:
        with self.db.connect() as conn:
            _install(conn, SPEECH.id)
            spec = SPEECH.spec.model_dump(exclude_none=True) | {
                "version": "2.0",
                "task_protocol": "1.0",
            }
            conn.execute(
                """UPDATE module_installations SET definition=definition::jsonb || %s WHERE id=%s""",
                (Jsonb({"processor": spec, "version": "0.3.0"}), SPEECH.id),
            )
            _policy(conn, SPEECH.id, scopes=["audio|*|audio/wav"])
            _policy(conn, SPEECH.id, 2)
            _policy(conn, SPEECH.id, 3, scopes=["audio|*|*"], confirmed=False)
            # 即使现有声明和确认行都超出旧内置上限，也不能继承有格式音频。
            conn.execute(
                """UPDATE module_installations SET definition=jsonb_set(
                   definition::jsonb,'{processor,inputs}','[{"type":"audio"}]') WHERE id=%s""",
                (SPEECH.id,),
            )
            self.check_migration(conn, {(1, SPEECH.id): ["audio|-|audio/wav"]})

    def test_retired_withdrawn_wrong_role_identity_and_version_stay_disabled(
        self,
    ) -> None:
        retired = "demo.conversation.main"
        app = "lab.app.main"
        mismatch = "lab.other.main"
        with self.db.connect() as conn:
            _install(conn, PROCESSOR, {"type": "imu"})
            _policy(conn, PROCESSOR, scopes=[CSV])
            conn.execute(
                "UPDATE processor_access SET enabled=false,policy_revision=%s",
                (uuid7(),),
            )
            conn.execute("DELETE FROM module_installations WHERE id=%s", (PROCESSOR,))
            _install(conn, SPEECH.id)
            # 冲突快照都给出可匹配 CSV 的声明，不能仅因缺少声明而碰巧通过。
            for name in (retired, app, mismatch):
                _install(conn, name, {"type": "imu"})
            _policy(conn, PROCESSOR, 2)  # 旧开关仍开，但安装已不在
            _policy(conn, retired, scopes=[CSV])
            _policy(conn, app, scopes=[CSV])
            _policy(conn, mismatch, scopes=[CSV])
            _policy(conn, SPEECH.id)
            conn.execute(
                """UPDATE module_installations SET definition=jsonb_set(definition::jsonb,'{role}','"app"'),
                   proof_digest='fixture' WHERE id=%s""",
                (app,),
            )
            conn.execute(
                """UPDATE module_installations SET definition=jsonb_set(definition::jsonb,'{id}','"demo.speech.main"')
                   WHERE id=%s""",
                (mismatch,),
            )
            conn.execute(
                """UPDATE module_installations SET definition=jsonb_set(definition::jsonb,'{version}','"9.9.9"')
                   WHERE id=%s""",
                (SPEECH.id,),
            )
            self.check_migration(conn, {})

    def test_pending_tasks_block_cutover_without_rewriting_history(self) -> None:
        with self.db.connect() as conn:
            revision = _policy(conn, PROCESSOR)
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision)
                   VALUES (1,%s,%s,%s,'1.0.0',%s)""",
                (uuid7(), uuid7(), PROCESSOR, revision),
            )
            for status in ("queued", "running"):
                if status == "running":
                    conn.execute(
                        "UPDATE processing_tasks SET status='running',claim_id=%s,lease_until=now()",
                        (uuid7(),),
                    )
                before = conn.execute("SELECT * FROM processing_tasks").fetchall()
                with (
                    self.subTest(status=status),
                    self.assertRaisesRegex(ValueError, "pending"),
                ):
                    migrate_processor_grants(conn)
                self.assertEqual(
                    conn.execute("SELECT * FROM processing_tasks").fetchall(), before
                )
            conn.execute(
                "UPDATE processing_tasks SET status='failed',failure='fixture',claim_id=NULL,lease_until=NULL"
            )
            history = conn.execute("SELECT * FROM processing_tasks").fetchall()
            self.check_migration(conn, {})
            self.assertEqual(
                conn.execute("SELECT * FROM processing_tasks").fetchall(), history
            )

    def test_invalid_scope_rolls_back_ddl_and_preserves_outer_work(self) -> None:
        with self.db.connect() as conn:
            _install(conn, PROCESSOR, {"type": "imu"})
            _policy(conn, PROCESSOR, scopes=[CSV, "gps|invalid|*"])
            before = conn.execute("SELECT * FROM processor_access").fetchall()
            with self.assertRaises(ValueError):
                migrate_processor_grants(conn)
            self.assertEqual(
                conn.execute("SELECT * FROM processor_access").fetchall(), before
            )
            conn.execute("UPDATE module_access SET scopes=%s", ([CSV],))
            self.check_migration(conn, {(1, PROCESSOR): [CSV]})

    def test_outer_failure_rolls_back_success_and_repeat_cannot_replay(self) -> None:
        with self.db.connect() as conn:
            _install(conn, SPEECH.id)
            _policy(conn, SPEECH.id)
            before = conn.execute("SELECT * FROM processor_access").fetchall()
        with (
            self.assertRaisesRegex(RuntimeError, "later step"),
            self.db.connect() as conn,
        ):
            migrate_processor_grants(conn)
            raise RuntimeError("later step failed")
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM processor_access").fetchall(), before
            )
            migrate_processor_grants(conn)
            conn.execute(
                "UPDATE processor_access SET enabled=false, approved_inputs='{}'"
            )
            revoked = conn.execute("SELECT * FROM processor_access").fetchall()
            with self.assertRaises(psycopg.errors.DuplicateColumn):
                migrate_processor_grants(conn)
            self.assertEqual(
                conn.execute("SELECT * FROM processor_access").fetchall(), revoked
            )

    def test_requires_outer_transaction_fresh_snapshot_and_v4(self) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE ear_instance SET schema_version=5")
            with self.assertRaisesRegex(ValueError, "schema version"):
                migrate_processor_grants(conn)
            conn.rollback()
            with self.assertRaisesRegex(ValueError, "outer transaction"):
                migrate_processor_grants(conn)
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            with (
                conn.transaction(),
                self.assertRaisesRegex(ValueError, "READ COMMITTED"),
            ):
                migrate_processor_grants(conn)

    def test_conflicting_writer_on_each_table_fails_without_waiting(self) -> None:
        with self.db.connect() as conn:
            conn.execute("SET LOCAL statement_timeout='2s'")
            for table in (
                "ear_instance",
                "module_installations",
                "module_access",
                "processor_access",
                "processing_tasks",
            ):
                with (
                    self.subTest(table=table),
                    psycopg.connect(self.db.dsn.get_secret_value()) as writer,
                ):
                    writer.execute(
                        sql.SQL("LOCK TABLE {} IN ROW EXCLUSIVE MODE").format(
                            sql.Identifier(table)
                        )
                    )
                    with self.assertRaises(psycopg.errors.LockNotAvailable):
                        migrate_processor_grants(conn)
            self.check_migration(conn, {})
