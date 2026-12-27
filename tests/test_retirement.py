"""保留历史不代表恢复退役模块。只在冻结 v4 合成数据库中演练。"""

from uuid import uuid7

from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from psycopg.types.json import Json

from src.eupho_core.common import API_PREFIX
from src.eupho_core.config import AuthConfig
from src.eupho_core.database import open_database
from src.eupho_core.processing.registry import RETIRED
from src.eupho_core.role_storage import ensure_role
from src.eupho_core.server import create_app
from tests import v4_fixture
from tests.test_auth import CREDENTIALS, LOGIN, PASSWORD, bearer

PROCESSOR = "demo.conversation.main"
APP = "ear.daily_report.main"


class RetirementTest(v4_fixture.V4DatabaseTest):
    def test_private_partition_and_history_survive_without_restoring_access(
        self,
    ) -> None:
        task, record, raw, subject, policy = [uuid7() for _ in range(5)]
        with self.db.connect() as conn:
            conn.execute(
                "INSERT INTO users(username,display_name,password_hash) VALUES ('historic','fixture',%s)",
                (PasswordHasher().hash(PASSWORD),),
            )
            conn.execute("INSERT INTO used_deliveries VALUES(%s)", (b"v" * 32,))
            for name, role in [(APP, "app"), (PROCESSOR, "processor")]:
                installation = uuid7()
                definition: dict[str, object] = {
                    "name": "已退役模块",
                    "id": name,
                    "version": "0.1.0",
                    "role": role,
                }
                if role == "app":
                    definition.update({"requested_permissions": ["records.read"]})
                conn.execute(
                    """INSERT INTO module_installations(id,installation_id,app_revision,definition,pages,proof_digest)
                    VALUES(%s,%s,%s,%s,'{}',%s)""",
                    (
                        name,
                        installation,
                        uuid7(),
                        Json(definition),
                        b"v" * 32 if role == "app" else None,
                    ),
                )
                if role == "app":
                    conn.execute(
                        "INSERT INTO module_access VALUES (%s,1,%s,%s,true,ARRAY['records.read'],'{}')",
                        (installation, subject, uuid7()),
                    )
            conn.execute(
                "INSERT INTO processor_access VALUES(1,%s,true,%s)", (PROCESSOR, policy)
            )
            conn.execute(
                """INSERT INTO processing_tasks(user_id,id,raw_data_id,processor,processor_version,policy_revision,status,attempts,result_count)
                VALUES (1,%s,%s,%s,'0.1.0',%s,'succeeded',1,1)""",
                (task, raw, PROCESSOR, policy),
            )
            conn.execute(
                """INSERT INTO records(user_id,id,raw_data_id,producer,producer_version,processing_id,started_at,revision,type,evidence,content)
                VALUES(1,%s,%s,%s,'0.1.0',%s,now(),%s,'note','user_stated','保留已编辑内容')""",
                (record, raw, PROCESSOR, task, uuid7()),
            )
        db = open_database(self.storage, self.base, upgrade=True)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT subject,enabled,permissions FROM app_access"
                ).fetchone(),
                {"subject": subject, "enabled": False, "permissions": []},
            )
            self.assertEqual(
                conn.execute(
                    "SELECT enabled,approved_inputs FROM processor_access"
                ).fetchone(),
                {"enabled": False, "approved_inputs": []},
            )
            for identity in RETIRED:
                for role in ["processor", "app"]:
                    with (
                        self.subTest(identity=identity, role=role),
                        self.assertRaises(ValueError),
                    ):
                        ensure_role(conn, identity, role)
        # 通过新客户端的真实认证路由读本人旧记录，不用安装项或在线服务。
        with TestClient(create_app(db, AuthConfig())) as client:
            token = (
                client.post(LOGIN, json=CREDENTIALS | {"username": "historic"})
                .raise_for_status()
                .json()["access_token"]
            )
            client.headers.update(bearer(token))
            self.assertEqual(
                client.get(API_PREFIX + "/modules").json(), {"modules": []}
            )
            self.assertEqual(
                client.get(API_PREFIX + "/users/me/module-grants").json(),
                {"grants": []},
            )
            self.assertEqual(
                client.get(f"{API_PREFIX}/processing/{task}")
                .raise_for_status()
                .json()["status"],
                "succeeded",
            )
            self.assertEqual(
                client.get(f"{API_PREFIX}/records/{record}")
                .raise_for_status()
                .json()["content"],
                "保留已编辑内容",
            )
            self.assertEqual(client.get("/api/dev0-1/modules").status_code, 404)
            self.assertEqual(
                client.get(f"{API_PREFIX}/processors/{PROCESSOR}/access").status_code,
                404,
            )
