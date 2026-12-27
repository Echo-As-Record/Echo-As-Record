"""v5 首次角色仲裁、v4 账户分区与授权上限的停服迁移。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid7

import psycopg
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Json, Jsonb

from src.eupho_core.database import open_database
from src.eupho_core.role_storage import ensure_role
from tests import support, v4_fixture

APP = "lab.example.main"
RETIRED = "ear.daily_report.main"
PROCESSOR = "lab.measure.main"
SCOPE = {
    "id": "report",
    "target": "本地模型",
    "purpose": "生成摘要",
    "categories": ["text"],
}


def _app(conn: Connection[DictRow], name: str, *, enabled: bool = True) -> UUID:
    definition: dict[str, object] = {
        "id": name,
        "role": "app",
        "name": "旧应用",
        "version": "1.0.0",
        "exports": [],
        "ui": {},
        "requested_permissions": ["records.read", "data.egress", "model.invoke"],
        "egress_scopes": [SCOPE, SCOPE | {"id": "other", "target": "另一个目标"}],
    }
    installation, subject = uuid7(), uuid7()
    digest = uuid7().bytes + uuid7().bytes
    conn.execute("INSERT INTO used_deliveries VALUES (%s)", (digest,))
    conn.execute(
        """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages,icon,proof_digest)
           VALUES (%s,%s,%s,%s,'{"default":{"old":true}}','icon',%s)""",
        (name, installation, uuid7(), Json(definition), digest),
    )
    conn.execute(
        """INSERT INTO module_access VALUES (%s,1,%s,%s,%s,ARRAY['records.read','data.egress'],ARRAY['report'])""",
        (installation, subject, uuid7(), enabled),
    )
    return subject


class RoleStorageTest(support.DatabaseTest):
    def test_reserved_identity_and_rollback(self) -> None:
        with self.db.connect() as conn:
            for name, role in (
                (RETIRED, "app"),
                ("demo.conversation.main", "processor"),
                ("demo.speech.main", "app"),
                ("eupho.core.main", "processor"),
                ("bad", "app"),
                (APP, "collector"),
            ):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    ensure_role(conn, name, role)
            self.assertEqual(conn.execute("SELECT * FROM module_roles").fetchall(), [])
            ensure_role(conn, "demo.speech.main", "processor")
            with conn.transaction(force_rollback=True):
                ensure_role(conn, APP, "app")
            ensure_role(conn, APP, "processor")
            ensure_role(conn, APP, "processor")
            with self.assertRaisesRegex(ValueError, "conflicting"):
                ensure_role(conn, APP, "app")

    def test_concurrent_first_admission_has_one_role(self) -> None:
        start = Barrier(2, timeout=5)

        def admit(role: str) -> str | None:
            with self.db.connect() as conn:
                start.wait()
                try:
                    ensure_role(conn, APP, role)
                except ValueError:
                    return None
                return role

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(admit, ["app", "processor"]))
        (winner,) = [role for role in results if role]
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM module_roles").fetchall(),
                [{"module_id": APP, "role": winner}],
            )


class RoleMigrationTest(v4_fixture.V4DatabaseTest):
    def setUp(self) -> None:
        super().setUp()
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES('alice','A','fixture'),('bob','B','fixture')"
            )
            self.subject = _app(conn, APP)

    def assert_v4_intact(self) -> None:
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT subject FROM module_access").fetchall(),
                [{"subject": self.subject}],
            )
            self.assertEqual(
                conn.execute("""SELECT to_regclass('app_access') AS apps,
                to_regclass('module_roles') AS roles,to_regclass('legacy_v4.module_access') AS archive""").fetchone(),
                {"apps": None, "roles": None, "archive": None},
            )
            self.assertIsNone(
                conn.execute("""SELECT 1 FROM pg_attribute WHERE
                (attrelid='processor_access'::regclass AND attname='approved_inputs') OR
                (attrelid='processing_tasks'::regclass AND attname='run_id')""").fetchone()
            )

    def test_upgrade_keeps_subjects_grant_limits_and_offline_archive(self) -> None:
        second = uuid7()
        with self.db.connect() as conn:
            retired = _app(conn, RETIRED)
            conn.execute(
                """INSERT INTO module_access SELECT installation_id,2,%s,%s,false,ARRAY['records.read'],'{}'
                   FROM module_installations WHERE id=%s""",
                (second, uuid7(), APP),
            )
            before = conn.execute(
                "SELECT * FROM module_access ORDER BY subject"
            ).fetchall()
            deliveries = conn.execute(
                "SELECT * FROM used_deliveries ORDER BY digest"
            ).fetchall()
            installations = conn.execute(
                "SELECT * FROM module_installations ORDER BY id"
            ).fetchall()
            instance = conn.execute(
                "SELECT instance_id,cursor_key FROM ear_instance"
            ).fetchone()
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)
        db = open_database(self.storage, self.base, upgrade=True)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT schema_version FROM ear_instance").fetchone(),
                {"schema_version": 7},
            )
            self.assertEqual(
                conn.execute("SELECT * FROM module_settings").fetchall(), []
            )
            self.assertEqual(
                conn.execute(
                    "SELECT instance_id,cursor_key FROM ear_instance"
                ).fetchone(),
                instance,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT * FROM legacy_v4.module_access ORDER BY subject"
                ).fetchall(),
                before,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT * FROM legacy_v4.module_installations ORDER BY id"
                ).fetchall(),
                installations,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT * FROM legacy_v4.used_deliveries ORDER BY digest"
                ).fetchall(),
                deliveries,
            )
            rows = conn.execute("SELECT * FROM app_access ORDER BY subject").fetchall()
            self.assertEqual(
                [row["subject"] for row in rows], [row["subject"] for row in before]
            )
            for row, previous in zip(rows, before, strict=True):
                self.assertNotEqual(row["policy_revision"], previous["policy_revision"])
                self.assertEqual(row["policy_revision"].version, 7)
            grants = {
                r["subject"]: (
                    r["module_id"],
                    r["user_id"],
                    r["enabled"],
                    r["permissions"],
                    r["approved_scopes"],
                )
                for r in rows
            }
            self.assertEqual(
                grants,
                {
                    self.subject: (
                        APP,
                        1,
                        True,
                        ["records.read", "data.egress"],
                        [SCOPE],
                    ),
                    second: (APP, 2, False, ["records.read"], []),
                    retired: (RETIRED, 1, False, [], []),
                },
            )
            with self.assertRaises(ValueError):
                ensure_role(conn, RETIRED, "app")
            with self.assertRaises(ValueError):
                ensure_role(conn, APP, "processor")
        self.assertEqual(open_database(self.storage, self.base, upgrade=True), db)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM app_access ORDER BY subject").fetchall(),
                rows,
            )

    def test_processor_history_format_edits_and_receipts_survive(self) -> None:
        raw, task, revision, installation = uuid7(), uuid7(), uuid7(), uuid7()
        definition = {
            "id": PROCESSOR,
            "name": "旧处理器",
            "role": "processor",
            "version": "1.0.0",
            "processor": {
                "service": "lab.measure",
                "version": "1.0",
                "inputs": [{"type": "imu"}],
                "outputs": [{"type": "reading", "evidence": "computed"}],
            },
        }
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO module_installations(id,installation_id,app_revision,definition,pages) VALUES(%s,%s,%s,%s,'{}')",
                (PROCESSOR, installation, uuid7(), Json(definition)),
            )
            conn.execute(
                "INSERT INTO module_access VALUES(%s,1,%s,%s,true,'{}',ARRAY['imu|-|text/csv'])",
                (installation, uuid7(), uuid7()),
            )
            conn.execute(
                "INSERT INTO processor_access VALUES (1,%s,true,%s)",
                (PROCESSOR, revision),
            )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,
                       policy_revision,status,attempts,result_count) VALUES (1,%s,%s,%s,'1.0.0',%s,'succeeded',1,1)""",
                (task, raw, PROCESSOR, revision),
            )
            conn.execute(
                "INSERT INTO processing_requests VALUES(1,%s,%s,false,%s)",
                (uuid7(), task, revision),
            )
            conn.execute(
                """INSERT INTO record_formats VALUES ('lab.reading.v1','{"type":"object"}','已确认')"""
            )
            conn.execute(
                """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,processing_id,
                started_at,revision,type,evidence,content,format,data)
                VALUES(1,%s,%s,%s,'1.0.0',%s,now(),%s,'reading','user_stated','历史编辑','lab.reading.v1','{}')""",
                (uuid7(), raw, PROCESSOR, task, uuid7()),
            )
            records = conn.execute("SELECT * FROM records").fetchall()
            formats = conn.execute("SELECT * FROM record_formats").fetchall()
            receipts = conn.execute("SELECT * FROM processing_requests").fetchall()
            (history,) = conn.execute("SELECT * FROM processing_tasks").fetchall()
        db = open_database(self.storage, self.base, upgrade=True)
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT * FROM records").fetchall(), records)
            self.assertEqual(
                conn.execute("SELECT * FROM record_formats").fetchall(), formats
            )
            self.assertEqual(
                conn.execute("SELECT * FROM processing_requests").fetchall(), receipts
            )
            self.assertEqual(
                conn.execute("SELECT * FROM processing_tasks").fetchone(),
                history
                | {"run_id": None, "rejection_reason": None, "rejection_message": None},
            )
            (policy,) = conn.execute("SELECT * FROM processor_access").fetchall()
            self.assertTrue(policy["enabled"])
            self.assertEqual(policy["approved_inputs"], ["imu|-|text/csv"])
            self.assertNotEqual(policy["policy_revision"], revision)
            with self.assertRaises(ValueError):
                ensure_role(conn, PROCESSOR, "app")

    def test_unproven_or_ambiguous_permissions_roll_back(self) -> None:
        for permissions, scopes in (
            (["model.invoke", "background.run"], []),
            (["data.egress"], ["unknown"]),
            (["data.egress"], []),
            ([], ["report"]),
            (["records.read"] * 2, []),
        ):
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE module_access SET permissions=%s,scopes=%s",
                    (permissions, scopes),
                )
            with (
                self.subTest(permissions=permissions, scopes=scopes),
                self.assertRaises(ValueError),
            ):
                open_database(self.storage, self.base, upgrade=True)
            self.assert_v4_intact()
        with self.db.connect() as conn:
            conn.execute("UPDATE module_access SET permissions='{}',scopes='{}'")
            conn.execute(
                "UPDATE module_installations SET definition=jsonb_set(definition::jsonb,'{egress_scopes}',%s)",
                (Jsonb([SCOPE, SCOPE | {"target": "另一目标"}]),),
            )
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base, upgrade=True)
        self.assert_v4_intact()

    def test_ambiguous_or_inconsistent_old_identity_is_not_inferred(self) -> None:
        with self.db.connect() as conn:
            (row,) = conn.execute(
                "SELECT definition FROM module_installations"
            ).fetchall()
        for change in (
            {"id": "lab.other.main"},
            {"id": "demo.speech.main"},
            {"role": None},
        ):
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE module_installations SET definition=%s",
                    (Json(row["definition"] | change),),
                )
            with self.subTest(change=change), self.assertRaises(ValueError):
                open_database(self.storage, self.base, upgrade=True)
            self.assert_v4_intact()
        with self.db.connect() as conn:
            conn.execute(
                """UPDATE module_installations SET definition=('{"role":"processor",' || substr(%s::text,2))::json""",
                (Json(row["definition"]),),
            )
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            open_database(self.storage, self.base, upgrade=True)
        self.assert_v4_intact()

    def test_same_id_processor_history_blocks_app_takeover(self) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO processor_access VALUES(1,%s,false,%s)", (APP, uuid7())
            )
        with self.assertRaisesRegex(ValueError, "conflicting"):
            open_database(self.storage, self.base, upgrade=True)
        self.assert_v4_intact()

    def test_lock_conflict_and_late_integrity_failure_roll_back(self) -> None:
        with psycopg.connect(self.storage.dsn.get_secret_value()) as writer:
            writer.execute("LOCK TABLE processing_requests IN ROW EXCLUSIVE MODE")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                open_database(self.storage, self.base, upgrade=True)
        self.assert_v4_intact()
        with self.db.connect() as conn:
            conn.execute("ALTER TABLE raw_data DROP CONSTRAINT raw_data_user_id_fkey")
        with self.assertRaisesRegex(ValueError, "外键"):
            open_database(self.storage, self.base, upgrade=True)
        self.assert_v4_intact()

    def test_missing_or_short_delivery_evidence_blocks_migration(self) -> None:
        for digest in [b"short", b"A" * 32]:
            with self.subTest(size=len(digest)):
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE module_installations SET proof_digest=%s", (digest,)
                    )
                with self.assertRaisesRegex(ValueError, "delivery evidence"):
                    open_database(self.storage, self.base, upgrade=True)
                self.assert_v4_intact()
