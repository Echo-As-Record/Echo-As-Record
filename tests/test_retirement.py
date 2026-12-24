"""旧安装仍在数据库时，目录、资源、依赖、调度和授权都不能把它们重新激活。"""

from uuid import uuid7

from psycopg.types.json import Json

from src.ear_core.modules.installation import requirements, stage_processor, withdraw
from src.ear_core.processing.registry import executable_registrations
from src.ear_core.processing.worker import claim_next
from tests.test_processor_delivery import MANIFEST, source
from tests.test_raw_api import UploadCase

PROCESSOR = "demo.conversation.main"
APP = "ear.daily_report.main"
API = "/api/dev0-1"


class RetirementTest(UploadCase):
    def test_empty_directory_and_no_reuse_of_reserved_identities(self) -> None:
        self.assertEqual(
            self.client.get(API + "/modules", headers=self.headers).json(),
            {"modules": []},
        )
        self.assertEqual(requirements(self.db), "additional_requires = []\n")
        for identity in (PROCESSOR, APP):
            namespace, name, _ = identity.split(".")
            text = MANIFEST.replace(
                'namespace = "lab"', f'namespace = "{namespace}"'
            ).replace('id = "measure"', f'id = "{name}"')
            with (
                self.subTest(identity=identity),
                self.assertRaisesRegex(ValueError, "reserved processor identity"),
            ):
                stage_processor(source(self.base, text), self.base / identity)
            self.assertFalse((self.base / identity).exists())

    def test_old_app_and_processor_snapshots_are_inert_but_history_survives(
        self,
    ) -> None:
        processor, app, proc_rev, app_rev, policy, task, record = (
            uuid7() for _ in range(7)
        )
        self.put(self.data).raise_for_status()
        # 旧安装均已启用，且包含执行声明和页面，不是只测试无效或缺失的安装行。
        proc = {
            "id": PROCESSOR,
            "role": "processor",
            "version": "0.2.0",
            "name": "旧模块",
            "processor": {
                "service": "demo.processor",
                "version": "2.0",
                "task_protocol": "1.0",
                "inputs": [{"type": "imu"}],
                "outputs": [{"type": "legacy", "evidence": "observed"}],
            },
        }
        old_app = {
            "id": APP,
            "name": "旧应用",
            "role": "app",
            "version": "0.2.0",
            "exports": [
                {
                    "service": "ear.reports",
                    "version": "1.0",
                    "methods": ["get"],
                    "slots": {"get": "load"},
                }
            ],
        }
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages,proof_digest)
              VALUES (%s,%s,%s,%s,'{}',NULL),(%s,%s,%s,%s,%s,%s)""",
                (
                    PROCESSOR,
                    processor,
                    proc_rev,
                    Json(proc),
                    APP,
                    app,
                    app_rev,
                    Json(old_app),
                    Json({"default": {"snapshot": True}}),
                    bytes(32),
                ),
            )
            conn.execute(
                "INSERT INTO processor_access VALUES (1,%s,true,%s)",
                (PROCESSOR, policy),
            )
            for identity in (processor, app):
                conn.execute(
                    "INSERT INTO module_access VALUES (%s,1,%s,%s,true,'{}',%s)",
                    (
                        identity,
                        uuid7(),
                        uuid7(),
                        ["imu|*|*"] if identity == processor else [],
                    ),
                )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,status,attempts,result_count)
                 VALUES (1,%s,%s,%s,'0.2.0',%s,'succeeded',1,1)""",
                (task, self.data["id"], PROCESSOR, policy),
            )
            conn.execute(
                """INSERT INTO records (user_id,id,raw_data_id,producer,producer_version,processing_id,started_at,revision,type,evidence,content)
               VALUES(1,%s,%s,%s,'0.2.0',%s,now(),%s,'legacy','user_stated','历史手改')""",
                (record, self.data["id"], PROCESSOR, task, uuid7()),
            )
        self.assertEqual(
            self.client.get(API + "/modules", headers=self.headers).json(),
            {"modules": []},
        )
        for identity, revision in ((processor, proc_rev), (app, app_rev)):
            path = f"{API}/modules/{identity}"
            for url in (path, f"{path}/resources/{revision}/default"):
                self.assertEqual(
                    self.client.get(url, headers=self.headers).status_code, 404
                )
            self.assertEqual(
                self.client.put(
                    path + "/access",
                    headers=self.headers,
                    json={
                        "enabled": True,
                        "granted_permissions": [],
                        "base_policy_revision": str(policy),
                    },
                ).status_code,
                404,
            )
            with self.assertRaises(ValueError):
                withdraw(self.db, identity, revision)
        self.assertEqual(
            self.client.get(
                f"{API}/processors/{PROCESSOR}/access", headers=self.headers
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"{self.path}/processing/{PROCESSOR}",
                headers=self.headers,
                json={
                    "request_id": str(uuid7()),
                    "policy_revision": str(policy),
                    "retry_processing_id": None,
                },
            ).status_code,
            404,
        )
        self.assertEqual(executable_registrations(self.db), [])
        self.assertEqual(requirements(self.db), "additional_requires = []\n")
        self.put(self.data | {"id": str(uuid7())}).raise_for_status()
        self.assertIsNone(claim_next(self.db, PROCESSOR))
        with self.db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT id FROM processing_tasks").fetchall(),
                [{"id": task}],
            )
            self.assertEqual(
                len(
                    conn.execute("SELECT * FROM module_access WHERE enabled").fetchall()
                ),
                2,
            )
        history = (
            self.client.get(f"{API}/processing/{task}", headers=self.headers)
            .raise_for_status()
            .json()
        )
        self.assertEqual(
            (history["processor"], history["status"]), (PROCESSOR, "succeeded")
        )
        item = (
            self.client.get(f"{API}/records/{record}", headers=self.headers)
            .raise_for_status()
            .json()
        )
        self.assertEqual(
            (item["content"], item["evidence"]), ("历史手改", "user_stated")
        )
