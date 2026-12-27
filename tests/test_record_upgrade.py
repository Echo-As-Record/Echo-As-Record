"""显式停服升级：从未安装 records.sql 的重写库 v1 开始。"""

import hashlib
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import LiteralString, cast
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid7

import psycopg
from pydantic import SecretStr

from src.eupho_core.config import StorageConfig
from src.eupho_core.database import SQL_DIR, InstanceChanged, open_database
from src.eupho_core.server import main
from tests.support import new_test_database
from tests.v4_fixture import V3_PROCESSING


class UpgradeOptionsTest(TestCase):
    def test_reject_init_options_before_loading_config(self) -> None:
        for option in ("--init", "--init-admin"):
            with (
                self.subTest(option=option),
                patch("src.eupho_core.server.load_config") as load,
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                main(["--upgrade-storage", option])
            self.assertEqual(error.exception.code, 2)
            load.assert_not_called()


class RecordUpgradeTest(TestCase):
    def setUp(self) -> None:
        socket = os.environ.get("EUPHO_TEST_SOCKET")
        if not socket:
            self.skipTest("用集成测试命令启用独立 PostgreSQL")
        self.dsn = new_test_database(Path(socket))
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.storage = StorageConfig(dsn=SecretStr(self.dsn), directory="files")
        files = self.base / self.storage.directory
        files.mkdir()
        self.instance = uuid7()
        self.marker = files / ".ear-instance"
        self.marker.write_text(str(self.instance), encoding="ascii")
        self.raw_id = uuid7()
        schema = (SQL_DIR / "schema.sql").read_text(encoding="utf-8")
        with psycopg.connect(self.dsn) as conn:
            conn.execute(cast(LiteralString, schema))
            conn.execute(
                "INSERT INTO ear_instance (schema_version, instance_id, cursor_key) VALUES (1, %s, %s)",
                (self.instance, bytes(range(32))),
            )
            conn.execute(
                """INSERT INTO users (username, display_name, is_admin, password_hash)
                   VALUES ('alice', 'Alice', true, 'fixture-a'), ('bob', 'Bob', false, 'fixture-b')"""
            )
            conn.execute(
                "INSERT INTO sessions VALUES (1, %s, %s, now() + interval '1 day')",
                (uuid7(), bytes(32)),
            )
            # 同一个原始数据 ID 在两个账号中独立存在，分别测试瞬时和区间。
            for owner in (1, 2):
                content = f"synthetic-{owner}".encode()
                (files / f"{owner}-{self.raw_id}").write_bytes(content)
                conn.execute(
                    """INSERT INTO raw_data (user_id, id, type, source_type, source_id,
                       capture_device_id, started_at, ended_at, timezone, file_size_bytes, sha256)
                       VALUES (%s, %s, 'audio', 'phone', %s, %s, '2026-12-01 08:00+08',
                               %s, 'Asia/Shanghai', %s, %s)""",
                    (
                        owner,
                        self.raw_id,
                        uuid7(),
                        uuid7(),
                        None if owner == 1 else "2026-12-01 08:01+08",
                        len(content),
                        hashlib.sha256(content).hexdigest(),
                    ),
                )

    def assert_v1_intact(self) -> None:
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT schema_version, to_regclass('records') FROM ear_instance"
                ).fetchall(),
                [(1, None)],
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM raw_data").fetchone(), (2,)
            )

    def test_explicit_cli_upgrade_preserves_data_and_never_rebuilds_deleted_base(
        self,
    ) -> None:
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)
        self.assert_v1_intact()
        queries: tuple[LiteralString, ...] = (
            "SELECT instance_id, cursor_key FROM ear_instance",
            "SELECT * FROM users ORDER BY id",
            "SELECT * FROM sessions",
            "SELECT * FROM raw_data ORDER BY user_id",
        )
        with psycopg.connect(self.dsn) as conn:
            before = [conn.execute(query).fetchall() for query in queries]
        path = self.base / "instance.toml"
        path.write_text(
            f'[storage]\ndsn = {json.dumps(self.dsn)}\ndirectory = "files"\n',
            encoding="utf-8",
        )
        with (
            patch("src.eupho_core.server.uvicorn.run") as run,
            redirect_stdout(io.StringIO()) as output,
        ):
            main(["--config", str(path), "--upgrade-storage"])
        run.assert_not_called()
        self.assertIn(str(self.instance), output.getvalue())
        db = open_database(self.storage, self.base)
        self.assertEqual(db.instance_id, self.instance)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                [conn.execute(query).fetchall() for query in queries], before
            )
            self.assertEqual(
                conn.execute("SELECT schema_version FROM ear_instance").fetchone(), (7,)
            )
            rows = conn.execute(
                """SELECT user_id, raw_data_id, type, producer, evidence, processing_id,
                          started_at, ended_at, timezone FROM records ORDER BY user_id"""
            ).fetchall()
            sources = conn.execute(
                "SELECT user_id, id, started_at, ended_at, timezone FROM raw_data ORDER BY user_id"
            ).fetchall()
            self.assertEqual(
                rows,
                [
                    (owner, rid, "base", "eupho.core.main", "observed", None, *times)
                    for owner, rid, *times in sources
                ],
            )
            conn.execute("DELETE FROM records WHERE user_id = 1")
            remaining = conn.execute("SELECT * FROM records").fetchall()
        self.assertEqual(open_database(self.storage, self.base, upgrade=True), db)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM records").fetchall(), remaining
            )
        for owner in (1, 2):
            self.assertEqual(
                (db.directory / f"{owner}-{self.raw_id}").read_bytes(),
                f"synthetic-{owner}".encode(),
            )

    def test_failed_version_write_rolls_back_ddl_and_backfill(self) -> None:
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                "ALTER TABLE ear_instance ADD CONSTRAINT stay_v1 CHECK (schema_version = 1)"
            )
        with self.assertRaises(psycopg.errors.CheckViolation):
            open_database(self.storage, self.base, upgrade=True)
        self.assert_v1_intact()
        with psycopg.connect(self.dsn) as conn:
            conn.execute("ALTER TABLE ear_instance DROP CONSTRAINT stay_v1")
        db = open_database(self.storage, self.base, upgrade=True)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) AS n FROM records").fetchone(), {"n": 2}
            )

    def test_v2_upgrade_preserves_edits_without_creating_tasks(self) -> None:
        sql = (SQL_DIR / "records.sql").read_text(encoding="utf-8")
        with psycopg.connect(self.dsn) as conn:
            conn.execute(cast(LiteralString, sql))
            conn.execute("UPDATE ear_instance SET schema_version=2")
            conn.execute(
                """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,revision,
                started_at,type,evidence,content) VALUES (1,%s,%s,'ear.core.main','0.1.0',%s,now(),'base','user_stated','手动修订')""",
                (uuid7(), self.raw_id, uuid7()),
            )
            before = conn.execute("SELECT * FROM records").fetchall()
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)
        db = open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(conn.execute("SELECT * FROM records").fetchall(), before)
        with db.connect() as current:
            self.assertEqual(
                current.execute("SELECT * FROM processor_access").fetchall(), []
            )
            self.assertEqual(
                current.execute("SELECT * FROM processing_tasks").fetchall(), []
            )

    def test_v3_blocks_pending_then_preserves_history_without_granting_access(
        self,
    ) -> None:
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                cast(
                    LiteralString, (SQL_DIR / "records.sql").read_text(encoding="utf-8")
                )
            )
            conn.execute(V3_PROCESSING)
            conn.execute("UPDATE ear_instance SET schema_version=3")
            rev = uuid7()
            conn.execute(
                "INSERT INTO processor_access VALUES (1,'demo.conversation.main',true,%s)",
                (rev,),
            )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision)
                VALUES (1,%s,%s,'demo.conversation.main','0.1.0',%s)""",
                (uuid7(), self.raw_id, rev),
            )
            before = conn.execute("SELECT * FROM processing_tasks").fetchall()
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)
        with self.assertRaisesRegex(ValueError, "pending"):
            open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM processing_tasks").fetchall(), before
            )
            self.assertEqual(
                conn.execute(
                    "SELECT schema_version,to_regclass('module_installations') FROM ear_instance"
                ).fetchone(),
                (3, None),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT enabled,policy_revision FROM processor_access"
                ).fetchone(),
                (True, rev),
            )
            # 由旧写者明确终止任务；升级不得代替操作者取消队列。
            conn.execute("UPDATE processing_tasks SET status='cancelled'")
            before = conn.execute("SELECT * FROM processing_tasks").fetchall()
            conn.execute(
                "INSERT INTO processor_access VALUES (2,'lab.example.main',true,%s)",
                (uuid7(),),
            )
        db = open_database(self.storage, self.base, upgrade=True)
        with db.connect() as conn:
            policies = conn.execute(
                "SELECT * FROM processor_access ORDER BY user_id"
            ).fetchall()
            self.assertEqual(len(policies), 2)
            for policy in policies:
                self.assertFalse(policy["enabled"])
                self.assertEqual(policy["approved_inputs"], [])
                self.assertNotEqual(policy["policy_revision"], rev)
            self.assertEqual(
                conn.execute("SELECT schema_version FROM ear_instance").fetchone(),
                {"schema_version": 7},
            )
            self.assertEqual(
                conn.execute(
                    "SELECT to_regclass('module_installations') AS old"
                ).fetchone(),
                {"old": None},
            )
        self.assertEqual(open_database(self.storage, self.base, upgrade=True), db)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT * FROM processor_access ORDER BY user_id"
                ).fetchall(),
                policies,
            )
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM processing_tasks").fetchall(),
                [(*row, None, None, None) for row in before],
            )

    def test_v5_explicit_upgrade_preserves_run_ids_receipts_and_grants(self) -> None:
        task, revision = uuid7(), uuid7()
        with psycopg.connect(self.dsn) as conn:
            for name in ("records.sql", "processing.sql", "apps.sql"):
                conn.execute(
                    cast(LiteralString, (SQL_DIR / name).read_text(encoding="utf-8"))
                )
            conn.execute("UPDATE ear_instance SET schema_version=5")
            conn.execute(
                "INSERT INTO module_roles VALUES('lab.count.main','processor'),('lab.list.main','app')"
            )
            conn.execute(
                "INSERT INTO app_access VALUES('lab.list.main',1,%s,%s,true,'{}','[]')",
                (uuid7(), uuid7()),
            )
            conn.execute(
                "INSERT INTO processor_access VALUES(1,'lab.count.main',true,%s,ARRAY['audio|*|*'])",
                (revision,),
            )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,run_id)
                VALUES (1,%s,%s,'lab.count.main','1.0.0',%s,%s)""",
                (task, self.raw_id, revision, uuid7()),
            )
            conn.execute(
                "INSERT INTO processing_requests VALUES(1,%s,%s,false,%s)",
                (uuid7(), task, revision),
            )
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)
        with self.assertRaisesRegex(ValueError, "pending"):
            open_database(self.storage, self.base, upgrade=True)
        queries: tuple[LiteralString, ...] = (
            "SELECT * FROM app_access",
            "SELECT * FROM processor_access",
            "SELECT * FROM processing_tasks",
            "SELECT * FROM processing_requests",
        )
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute("SELECT status FROM processing_tasks").fetchone(),
                ("queued",),
            )
            conn.execute(
                "UPDATE processing_tasks SET status='succeeded',attempts=1,result_count=0"
            )
            conn.execute(
                "ALTER TABLE ear_instance ADD CONSTRAINT stay_v5 CHECK (schema_version=5)"
            )
            before = [conn.execute(q).fetchall() for q in queries]
        with self.assertRaises(psycopg.errors.CheckViolation):
            open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT schema_version,to_regclass('module_settings') FROM ear_instance"
                ).fetchone(),
                (5, None),
            )
            self.assertEqual([conn.execute(q).fetchall() for q in queries], before)
            conn.execute("ALTER TABLE ear_instance DROP CONSTRAINT stay_v5")
        with psycopg.connect(self.dsn) as reader:
            reader.execute("SELECT * FROM app_access")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                open_database(self.storage, self.base, upgrade=True)
        db = open_database(self.storage, self.base, upgrade=True)
        self.assertEqual(db.instance_id, self.instance)
        self.assertEqual(open_database(self.storage, self.base, upgrade=True), db)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute("SELECT schema_version FROM ear_instance").fetchone(), (7,)
            )
            self.assertEqual(
                conn.execute("SELECT * FROM module_settings").fetchall(), []
            )
            self.assertEqual([conn.execute(q).fetchall() for q in queries], before)

    def _v6(self) -> None:
        with psycopg.connect(self.dsn) as conn:
            for name in ("records.sql", "processing.sql", "apps.sql", "settings.sql"):
                conn.execute(
                    cast(LiteralString, (SQL_DIR / name).read_text(encoding="utf-8"))
                )
            conn.execute("UPDATE ear_instance SET schema_version=6")
            conn.execute("""INSERT INTO module_roles VALUES
                ('ear.audio.ambient','processor'),('example.samples.daylist','app')""")
            conn.execute(
                "INSERT INTO app_access VALUES ('example.samples.daylist',1,%s,%s,true,'{}','[]')",
                (uuid7(), uuid7()),
            )
            for name in ("ear.audio.ambient", "example.samples.daylist"):
                conn.execute(
                    """INSERT INTO module_settings VALUES (%s,1,%s,%s,'{"x":1}')""",
                    (name, uuid7(), bytes(32)),
                )
            policy, task = uuid7(), uuid7()
            conn.execute(
                "INSERT INTO processor_access VALUES(1,'ear.audio.ambient',true,%s,ARRAY['audio|*|*'])",
                (policy,),
            )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,status,run_id)
                VALUES (1,%s,%s,'ear.audio.ambient','0.1.0',%s,'cancelled',%s)""",
                (task, self.raw_id, policy, uuid7()),
            )
            conn.execute(
                "INSERT INTO processing_requests VALUES(1,%s,%s,false,%s)",
                (uuid7(), task, policy),
            )
            conn.execute(
                """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,revision,started_at,type,evidence,content)
                VALUES (1,%s,%s,'ear.core.main','0.11.0',%s,now(),'base','user_stated','已编辑')""",
                (uuid7(), self.raw_id, uuid7()),
            )
            conn.execute(
                """INSERT INTO record_formats VALUES ('ear_audio.ambient.v1','{}','{label}')"""
            )

    def test_v6_retains_history_and_settings_without_transferring_authority(
        self,
    ) -> None:
        self._v6()
        queries: tuple[LiteralString, ...] = (
            "SELECT * FROM records",
            "SELECT * FROM record_formats",
            "SELECT * FROM processing_tasks",
            "SELECT * FROM processing_requests",
            "SELECT * FROM module_settings ORDER BY module_id",
            "SELECT * FROM app_access",
            "SELECT * FROM sessions",
            "SELECT * FROM raw_data ORDER BY user_id",
        )
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base)
        with psycopg.connect(self.dsn) as conn:
            before = [conn.execute(q).fetchall() for q in queries]
            old = conn.execute("SELECT * FROM processor_access").fetchall()
            conn.execute(
                "ALTER TABLE ear_instance ADD CONSTRAINT stay_v6 CHECK (schema_version=6)"
            )
        with self.assertRaises(psycopg.errors.CheckViolation):
            open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute("SELECT * FROM processor_access").fetchall(), old
            )
            conn.execute("ALTER TABLE ear_instance DROP CONSTRAINT stay_v6")
        db = open_database(self.storage, self.base, upgrade=True)
        self.assertEqual(db.instance_id, self.instance)
        self.assertEqual(open_database(self.storage, self.base, upgrade=True), db)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual([conn.execute(q).fetchall() for q in queries], before)
            self.assertEqual(
                conn.execute("SELECT schema_version FROM ear_instance").fetchone(), (7,)
            )
            self.assertEqual(
                conn.execute(
                    "SELECT processor,enabled,approved_inputs FROM processor_access"
                ).fetchall(),
                [("ear.audio.ambient", False, ["audio|*|*"])],
            )
            # 新旧来源共存且可编辑，仍拒绝第三方作为基础记录生产者。
            conn.execute("UPDATE records SET content='保留来源'")
            conn.execute(
                """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,revision,started_at,type,evidence,content)
                VALUES (2,%s,%s,'eupho.core.main','0.12.0',%s,now(),'base','observed','新记录')""",
                (uuid7(), self.raw_id, uuid7()),
            )
            self.assertEqual(
                conn.execute(
                    "SELECT producer FROM records ORDER BY user_id"
                ).fetchall(),
                [("ear.core.main",), ("eupho.core.main",)],
            )
            with self.assertRaises(psycopg.errors.CheckViolation), conn.transaction():
                conn.execute("UPDATE records SET producer='lab.fake.main'")

    def test_v6_rejects_name_collision_and_pending_work(self) -> None:
        self._v6()
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                "INSERT INTO module_roles VALUES('eupho.audio.ambient','processor')"
            )
        with self.assertRaisesRegex(ValueError, "已被占用"):
            open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                "DELETE FROM module_roles WHERE module_id='eupho.audio.ambient'"
            )
            conn.execute("UPDATE processing_tasks SET status='queued'")
        with self.assertRaisesRegex(ValueError, "pending"):
            open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT schema_version,enabled FROM ear_instance,processor_access"
                ).fetchone(),
                (6, True),
            )

    def test_live_reader_blocks_upgrade(self) -> None:
        with psycopg.connect(self.dsn) as reader:
            reader.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
            reader.execute("SELECT instance_id FROM ear_instance")
            with self.assertRaises(psycopg.errors.LockNotAvailable):
                open_database(self.storage, self.base, upgrade=True)
        self.assert_v1_intact()

    def test_wrong_directory_and_unknown_version_are_rejected(self) -> None:
        self.marker.write_text(str(uuid7()), encoding="ascii")
        with self.assertRaises(ValueError):
            open_database(self.storage, self.base, upgrade=True)
        self.assert_v1_intact()
        self.marker.write_text(str(self.instance), encoding="ascii")
        db = open_database(self.storage, self.base, upgrade=True)
        with psycopg.connect(self.dsn) as conn:
            conn.execute("UPDATE ear_instance SET schema_version = 99")
        with self.assertRaises(InstanceChanged), db.connect():
            self.fail("已打开的实例不得继续使用未知版本")
        for upgrade in (False, True):
            with self.subTest(upgrade=upgrade), self.assertRaises(ValueError):
                open_database(self.storage, self.base, upgrade=upgrade)
