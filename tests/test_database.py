from dataclasses import replace
from typing import Literal, LiteralString, cast
from unittest import TestCase
from uuid import uuid7

import psycopg
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb
from pydantic import SecretStr, TypeAdapter, ValidationError

from src.eupho_core.auth import prepare_admin
from src.eupho_core.common import Timestamp
from src.eupho_core.config import Config, StorageConfig
from src.eupho_core.database import SQL_DIR, InstanceChanged, open_database
from src.eupho_core.processing.live_tasks import recover_interrupted
from tests.support import DatabaseTest


def _seed_history(conn: psycopg.Connection[DictRow]) -> None:
    revision, task_id = uuid7(), uuid7()
    conn.execute(
        "INSERT INTO users(username,display_name,is_admin,password_hash) VALUES ('owner','Owner',true,'fixture')"
    )
    conn.execute("INSERT INTO module_roles VALUES ('lab.count.main','processor')")
    conn.execute(
        """INSERT INTO processor_access(user_id,processor,enabled,policy_revision,approved_inputs)
        VALUES (1,'lab.count.main',true,%s,ARRAY['audio|*|audio/wav'])""",
        (revision,),
    )
    conn.execute(
        """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,
        policy_revision,run_id,status,attempts,result_count)
        VALUES (1,%s,%s,'lab.count.main','1.0.0',%s,%s,'succeeded',1,2)""",
        (task_id, uuid7(), revision, uuid7()),
    )
    conn.execute(
        "INSERT INTO processing_requests VALUES (1,%s,%s,false,%s)",
        (uuid7(), task_id, revision),
    )


class DatabaseIdentityTest(DatabaseTest):
    def test_fresh_database_has_only_online_v3_tables(self) -> None:
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT schema_version FROM eupho_instance").fetchone(),
                {"schema_version": 3},
            )
            for absent in (
                "module_installations",
                "module_access",
                "used_deliveries",
            ):
                self.assertEqual(
                    conn.execute(
                        "SELECT to_regclass(%s) AS relation", (absent,)
                    ).fetchone(),
                    {"relation": None},
                )
            conn.execute("SELECT module_id, role FROM module_roles LIMIT 0")
            self.assertEqual(
                conn.execute(
                    "SELECT module_id,user_id,revision,schema_hash,settings FROM module_settings"
                ).fetchall(),
                [],
            )
            conn.execute(
                "SELECT module_id,user_id,subject,policy_revision,enabled,permissions,approved_scopes FROM app_access LIMIT 0"
            )
            conn.execute("SELECT approved_inputs FROM processor_access LIMIT 0")
            conn.execute(
                "SELECT run_id,rejection_reason,rejection_message,coverage FROM processing_tasks LIMIT 0"
            )

    def test_partial_result_constraints(self) -> None:
        coverage: dict[str, object] = {
            "succeeded_units": 1,
            "failed_units": 2,
            "gaps": [],
            "gaps_truncated": False,
        }
        partial = Jsonb(coverage)
        with self.db.connect() as conn:
            _seed_history(conn)
            conn.execute(
                "UPDATE processing_tasks SET status='partial',result_count=0,coverage=%s",
                (partial,),
            )
            for status, count, failure, value in (
                ("partial", None, None, partial),
                ("partial", -1, None, partial),
                ("partial", 0, "error", partial),
                ("partial", 1, None, None),
                ("succeeded", 1, None, partial),
                ("succeeded", None, None, None),
                ("failed", None, "error", partial),
                ("failed", 0, "error", None),
                ("failed", None, None, None),
                ("queued", None, None, partial),
                ("unknown", None, None, None),
            ):
                with (
                    self.subTest(status=status, count=count, failure=failure),
                    self.assertRaises(psycopg.errors.CheckViolation),
                    conn.transaction(),
                ):
                    conn.execute(
                        "UPDATE processing_tasks SET status=%s,result_count=%s,failure=%s,coverage=%s",
                        (status, count, failure, value),
                    )
            invalid_values: tuple[object, ...] = (
                None,
                {},
                {"succeeded_units": 1, "failed_units": 1, "gaps": []},
                coverage | {"succeeded_units": 0},
                coverage | {"failed_units": 1.5},
                coverage | {"failed_units": "2"},
                coverage | {"gaps": "missing"},
                coverage | {"gaps_truncated": 1},
                coverage | {"extra": True},
            )
            for invalid in invalid_values:
                with (
                    self.subTest(coverage=invalid),
                    self.assertRaises(psycopg.errors.CheckViolation),
                    conn.transaction(),
                ):
                    conn.execute(
                        "UPDATE processing_tasks SET coverage=%s", (Jsonb(invalid),)
                    )
            self.assertEqual(
                conn.execute(
                    "SELECT status,result_count,coverage FROM processing_tasks"
                ).fetchone(),
                {"status": "partial", "result_count": 0, "coverage": coverage},
            )

    def test_persistent_identity_and_directory_binding(self) -> None:
        self.assertEqual(self.db.instance_id.version, 7)
        self.assertEqual(open_database(self.storage, self.base), self.db)
        with self.assertRaisesRegex(ValueError, "空数据库"):
            open_database(self.storage, self.base, initialize=True)
        self.assertEqual(open_database(self.storage, self.base), self.db)
        other = self.new_storage("other")
        second = open_database(other, self.base, initialize=True)
        self.assertNotEqual(second.instance_id, self.db.instance_id)
        self.assertNotEqual(second.cursor_key, self.db.cursor_key)
        switched = replace(self.db, dsn=second.dsn)
        with self.assertRaises(RuntimeError), switched.connect():
            self.fail("错配实例不得获得业务连接")
        mismatched = StorageConfig(dsn=other.dsn, directory=self.storage.directory)
        with self.assertRaises(ValueError):
            open_database(mismatched, self.base)

    def test_foreign_database_is_neither_opened_nor_initialized(self) -> None:
        # 相同的数字版本甚至匹配的文件标记也不能把别的库当作 Eupho。
        with self.db.connect() as conn:
            conn.execute("ALTER TABLE eupho_instance RENAME TO foreign_instance")
            before = conn.execute("SELECT * FROM foreign_instance").fetchall()
        marker = self.db.directory / ".eupho-instance"
        for initialize in (False, True):
            with self.subTest(initialize=initialize), self.assertRaises(ValueError):
                open_database(self.storage, self.base, initialize=initialize)
        with psycopg.Connection[DictRow].connect(
            self.storage.dsn.get_secret_value(), row_factory=dict_row
        ) as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM foreign_instance").fetchall(), before
            )
            self.assertEqual(
                conn.execute("SELECT to_regclass('eupho_instance') AS name").fetchone(),
                {"name": None},
            )
        self.assertEqual(marker.read_text(), str(self.db.instance_id))

    def test_wrong_version_rejected_on_open_and_during_use(self) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE eupho_instance SET schema_version=99")
        with self.assertRaises(InstanceChanged), self.db.connect():
            self.fail("实例版本变化后不能继续访问")
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)

    def test_nonempty_directory_does_not_initialize_or_overwrite(self) -> None:
        other = self.new_storage("occupied")
        target = self.base / other.directory
        target.mkdir()
        sentinel = target / ".foreign-instance"
        sentinel.write_bytes(b"unchanged")
        with self.assertRaisesRegex(ValueError, "空的原件目录"):
            open_database(other, self.base, initialize=True)
        self.assertEqual(list(target.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"unchanged")
        with psycopg.connect(other.dsn.get_secret_value()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT to_regclass('eupho_instance'),to_regclass('users')"
                ).fetchone(),
                (None, None),
            )

    def test_only_core_can_produce_base_records(self) -> None:
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES ('demo','demo','fixture')"
            )
            with self.assertRaises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute(
                    """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,revision,started_at,type,evidence,content)
                    VALUES (1,%s,%s,'lab.other.main','1.0.0',%s,now(),'base','observed','test')""",
                    (uuid7(), uuid7(), uuid7()),
                )

    def test_second_writer_must_not_interrupt_live_work(self) -> None:
        with self.db.writer() as first:
            with first.connect() as conn:
                conn.execute(
                    "INSERT INTO users(username,display_name,password_hash) VALUES ('alpha','a','fixture')"
                )
                revision = uuid7()
                conn.execute(
                    "INSERT INTO processor_access(user_id, processor,enabled,policy_revision) VALUES(1,'lab.count.main',true,%s)",
                    (revision,),
                )
                for status in ("running", "queued"):
                    conn.execute(
                        """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id,status,claim_id,lease_until)
                      VALUES(1,%s,%s,'lab.count.main','1.0.0',%s,%s,%s,%s,CASE WHEN %s THEN now()+interval '60 seconds' END)""",
                        (
                            uuid7(),
                            uuid7(),
                            revision,
                            uuid7(),
                            status,
                            uuid7() if status == "running" else None,
                            status == "running",
                        ),
                    )
            other = open_database(self.storage, self.base)
            with self.assertRaises(InstanceChanged), other.writer() as duplicate:
                recover_interrupted(duplicate)
            with first.connect() as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT status FROM processing_tasks ORDER BY status"
                    ).fetchall(),
                    [{"status": "queued"}, {"status": "running"}],
                )
        with self.db.writer() as replacement:
            with self.assertRaises(InstanceChanged):
                recover_interrupted(first)
            with replacement.connect() as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT status FROM processing_tasks ORDER BY status"
                    ).fetchall(),
                    [{"status": "cancelled"}, {"status": "failed"}],
                )
            self.assertEqual(recover_interrupted(replacement), 0)


class MigrationTest(DatabaseTest):
    def _legacy(self, version: Literal[1, 2]) -> None:
        with self.db.connect() as conn:
            # 用两版共用的原始 DDL 重建旧任务约束，不能只把新库版本号改小。
            conn.execute(
                "DROP TABLE processing_requests,processing_tasks,processor_access"
            )
            conn.execute(cast(LiteralString, (SQL_DIR / "processing.sql").read_text()))
            _seed_history(conn)
            if version == 1:
                conn.execute("DROP TABLE admin_settings")
                conn.execute("ALTER TABLE eupho_instance DROP COLUMN admin_initialized")
            else:
                conn.execute("UPDATE eupho_instance SET admin_initialized=true")
                conn.execute("UPDATE admin_settings SET session_days=7")
            conn.execute("UPDATE eupho_instance SET schema_version=%s", (version,))

    def test_v1_metadata_and_accounts_survive_restart(self) -> None:
        self._legacy(1)
        upgraded = open_database(self.storage, self.base, managed=True)
        self.assertEqual(upgraded, self.db)
        with upgraded.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT admin_initialized FROM eupho_instance").fetchone(),
                {"admin_initialized": True},
            )
            self.assertEqual(
                conn.execute("SELECT username FROM users").fetchall(),
                [{"username": "owner"}],
            )
            conn.execute("UPDATE admin_settings SET session_days=7")
        with open_database(self.storage, self.base, managed=True).connect() as conn:
            self.assertEqual(
                conn.execute("SELECT session_days FROM admin_settings").fetchone(),
                {"session_days": 7},
            )

    def test_v1_still_requires_an_existing_admin(self) -> None:
        self._legacy(1)
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            conn.execute("UPDATE users SET is_admin=false")
        with self.assertRaisesRegex(ValueError, "管理员初始化"):
            open_database(self.storage, self.base, managed=True)

    def test_v2_preserves_grants_history_receipts_and_settings(self) -> None:
        self._legacy(2)
        history = """SELECT to_jsonb(t)-'coverage' AS task, to_jsonb(p) AS grant_row,
            to_jsonb(r) AS receipt FROM processing_tasks t
            JOIN processor_access p USING (user_id,processor)
            JOIN processing_requests r ON r.user_id=t.user_id AND r.processing_id=t.id"""
        with psycopg.Connection[DictRow].connect(
            self.storage.dsn.get_secret_value(), row_factory=dict_row
        ) as conn:
            # v2 的完成标志已有权威性，不能因为账号角色变动而重新引导管理员。
            conn.execute("UPDATE users SET is_admin=false")
            before = conn.execute(history).fetchone()
            self.assertIsNotNone(before)
        upgraded = open_database(self.storage, self.base, managed=True)
        self.assertEqual(upgraded, self.db)
        with upgraded.connect() as conn:
            self.assertEqual(conn.execute(history).fetchone(), before)
            self.assertEqual(
                conn.execute(
                    "SELECT status,result_count,coverage FROM processing_tasks"
                ).fetchone(),
                {"status": "succeeded", "result_count": 2, "coverage": None},
            )
            self.assertEqual(
                conn.execute(
                    "SELECT is_admin,session_days FROM users CROSS JOIN admin_settings"
                ).fetchone(),
                {"is_admin": False, "session_days": 7},
            )
            conn.execute("""UPDATE processing_tasks SET status='partial',
                coverage='{"succeeded_units":1,"failed_units":1,"gaps":[],"gaps_truncated":false}'""")
        with (
            open_database(self.storage, self.base, managed=True).writer() as writer,
            writer.connect() as conn,
        ):
            self.assertEqual(
                conn.execute("SELECT status FROM processing_tasks").fetchone(),
                {"status": "partial"},
            )

    def test_v2_requires_managed_start_without_another_writer(self) -> None:
        with self.db.writer():
            self._legacy(2)
            with self.assertRaisesRegex(ValueError, "Tenon"):
                open_database(self.storage, self.base)
            with self.assertRaises(InstanceChanged):
                open_database(self.storage, self.base, managed=True)
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            conn.execute("SELECT 1 FROM processing_tasks")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                open_database(self.storage, self.base, managed=True)
        self.assertEqual(open_database(self.storage, self.base, managed=True), self.db)

    def test_v2_incomplete_bootstrap_rolls_back_v3(self) -> None:
        self._legacy(2)
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            conn.execute("UPDATE eupho_instance SET admin_initialized=false")
        with self.assertRaisesRegex(ValueError, "初始化未完成"):
            open_database(self.storage, self.base, managed=True)
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            self.assertEqual(
                conn.execute("""SELECT schema_version,admin_initialized,session_days
                    FROM eupho_instance CROSS JOIN admin_settings""").fetchone(),
                (2, False, 7),
            )
            self._assert_legacy_tasks(conn)

    def _assert_legacy_tasks(
        self, conn: psycopg.Connection[tuple[object, ...]]
    ) -> None:
        self.assertEqual(
            conn.execute(
                "SELECT status,result_count,to_jsonb(t) ? 'coverage' FROM processing_tasks t"
            ).fetchone(),
            ("succeeded", 2, False),
        )
        with self.assertRaises(psycopg.errors.CheckViolation), conn.transaction():
            conn.execute("UPDATE processing_tasks SET status='partial'")

    def test_no_migration_on_mismatch_or_incomplete_database(self) -> None:
        self._legacy(1)
        marker = self.db.directory / ".eupho-instance"
        marker.write_text(str(uuid7()))
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base, managed=True)
        marker.write_text(str(self.db.instance_id))
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            conn.execute("DROP TABLE module_settings")
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base, managed=True)
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            self.assertEqual(
                conn.execute(
                    """SELECT schema_version,to_regclass('admin_settings'),
                    to_jsonb(i) ? 'admin_initialized' FROM eupho_instance i"""
                ).fetchone(),
                (1, None, False),
            )
            self._assert_legacy_tasks(conn)

    def test_v3_marker_alone_cannot_upgrade_task_storage(self) -> None:
        self._legacy(2)
        with psycopg.connect(self.storage.dsn.get_secret_value()) as conn:
            conn.execute("UPDATE eupho_instance SET schema_version=3")
        with self.assertRaisesRegex(ValueError, "处理任务存储不完整"):
            open_database(self.storage, self.base, managed=True)

    def test_bootstrap_reopen_does_not_reseed(self) -> None:
        storage = self.new_storage("new")
        db = open_database(
            storage,
            self.base,
            initialize=True,
            admin=prepare_admin("Initial", "synthetic-only"),
            managed=True,
        )
        with db.connect() as conn:
            row = conn.execute(
                "SELECT username,password_hash FROM users WHERE is_admin"
            ).fetchone()
            assert row is not None
            self.assertEqual(row["username"], "initial")
            self.assertTrue(row["password_hash"].startswith("$argon2id$"))
            conn.execute("UPDATE users SET is_admin=false")
        opened = open_database(storage, self.base, managed=True)
        with opened.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT is_admin FROM users").fetchall(),
                [{"is_admin": False}],
            )
            conn.execute("UPDATE eupho_instance SET admin_initialized=false")
        with self.assertRaises(ValueError):
            open_database(storage, self.base, managed=True)


class SettingsTest(TestCase):
    def test_storage_repr_hides_dsn(self) -> None:
        self.assertNotIn(
            "private-value",
            repr(StorageConfig(dsn=SecretStr("private-value"), directory="data")),
        )

    def test_config_and_nested_models_are_frozen(self) -> None:
        storage = StorageConfig(dsn=SecretStr("dbname=test"), directory="files")
        config = Config()
        for model, field, value in (
            (config, "server", None),
            (config.server, "port", 9000),
            (storage, "directory", "other"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ValidationError) as error:
                    setattr(model, field, value)
                self.assertEqual(error.exception.errors()[0]["type"], "frozen_instance")

    def test_absolute_time(self) -> None:
        adapter = TypeAdapter(Timestamp)
        stamp = adapter.validate_python("2026-12-18T00:00:00+08:00")
        self.assertEqual(
            adapter.dump_python(stamp, mode="json"), "2026-12-17T16:00:00.000000Z"
        )
        for value in (
            0,
            "2026-12-18",
            "2026-12-18T00:00:00+00:60",
            "0001-01-01T00:00:00+01:00",
        ):
            with self.assertRaises(ValidationError):
                adapter.validate_python(value)
